"""
Morrisons Points Bot
--------------------
A Discord bot that signs in to one or more Morrisons accounts and tells you how
many More points each one has. Handy for checking a whole family at once.

Nothing is stored. You type the accounts into a private form each time, the bot
checks them and then throws the details away. No emails or passwords are kept on
disk, and the bot uses a fresh browser each time.

Commands (only you, the OWNER_ID, can use them):
  /check        Open a private form, paste your accounts, and get each one's points
  /code         Give the bot the sign-in code Morrisons emailed or texted you
  /screenshot   See what the bot's browser saw last time (handy if something breaks)

In the /check form, put one account per line as `email:password`. Anything after
a "|" is ignored, so pasting a combo list works too:

    mum@example.com:herpassword
    dad@example.com:hispassword | whatever | junk
    me@example.com:mypassword
"""

import asyncio
import io
import logging
import os
import re
import time

import discord
from discord import app_commands
from playwright.async_api import async_playwright

# ---------------------------------------------------------------- settings ---

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
CODE_WAIT_MINUTES = 5
MAX_ACCOUNTS = 10

HOME_URL = "https://groceries.morrisons.com/"
LOGIN_URL = "https://groceries.morrisons.com/login"
MORE_URL = "https://more.morrisons.com/tabs/home"  # the More dashboard, where points and Fivers are shown
FIVER_POINTS = 5000  # 5,000 More points = one £5 Fiver
MORRISONS_GREEN = 0x00563F

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("morrisons-bot")


class NeedsAttention(Exception):
    """Something the bot can't sort out on its own (wrong password, captcha, etc)."""


# ------------------------------------------------------------- accounts ---
#
# Accounts live only in memory for the length of one /check. An account is
# {"label": "Mum", "email": "...", "password": "..."}.

def parse_accounts(text: str) -> list[dict]:
    """Turn the pasted form text into a list of accounts. Raises NeedsAttention on bad input.

    Each line is `email:password`, and anything after a `|` is ignored. So a
    "combo" line like `mum@example.com:secret | whatever | junk` works: only the
    first part, up to the first `|`, is read, and that part is split on the first
    `:` into email and password.
    """
    accounts, seen = [], set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue

        combo = line.split("|", 1)[0].strip()  # drop everything after the first |
        if ":" not in combo:
            raise NeedsAttention(
                f"Couldn't read this line:\n`{line}`\n"
                "Use `email:password` (anything after a `|` is ignored)."
            )
        email, password = combo.split(":", 1)
        email, password = email.strip(), password.strip()

        if "@" not in email or not password:
            raise NeedsAttention(
                f"This line is missing an email or password:\n`{line}`\n"
                "Use `email:password` (anything after a `|` is ignored)."
            )
        key = email.lower()
        if key in seen:
            continue  # skip a repeated email
        seen.add(key)
        accounts.append({"label": email, "email": email, "password": password})

    if not accounts:
        raise NeedsAttention("No accounts found. Put one account per line, like `Mum | mum@example.com | password`.")
    if len(accounts) > MAX_ACCOUNTS:
        raise NeedsAttention(f"That's {len(accounts)} accounts. Please keep it to {MAX_ACCOUNTS} at a time.")
    return accounts


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:2] + "***@" + domain) if domain else email[:2] + "***"


# ------------------------------------------------------- reading the points ---

# Runs inside the Morrisons More dashboard. The points balance is shown as the
# main content (a big number next to the word "points"), so find the "N points"
# on the page that's drawn in the largest text.
EXTRACT_POINTS_JS = r"""
() => {
  const toNumber = (s) => parseInt(String(s).replace(/[,\s]/g, ""), 10);
  const sane = (n) => !Number.isNaN(n) && n >= 0 && n < 10000000;
  const plainNumber = /^([\d]{1,3}(?:,[\d]{3})+|[\d]+)$/;   // "16,175" or "250"

  // Numbers inside a slider / progress / gauge are axis marks (e.g. the
  // 15,000-20,000 track under the balance), NOT the balance itself.
  const inSliderWidget = (el) => {
    let node = el;
    for (let i = 0; i < 6 && node; i++) {
      const role = (node.getAttribute && node.getAttribute("role")) || "";
      if (/slider|progressbar|meter/i.test(role)) return true;
      if (node.tagName === "INPUT" && /range/i.test(node.getAttribute("type") || "")) return true;
      if (node.hasAttribute && (node.hasAttribute("aria-valuemin") ||
          node.hasAttribute("aria-valuemax") || node.hasAttribute("aria-valuenow"))) return true;
      const id = (node.className && node.className.baseVal !== undefined)
        ? node.className.baseVal : (node.className || "");
      if (/slider|progress|range|track|rail|gauge|meter/i.test((id + " " + (node.id || "")))) return true;
      node = node.parentElement;
    }
    return false;
  };

  // Collect every on-screen number drawn as plain text (no £/$/€/%), via a
  // text-node walk so it works whatever wraps the number. Each record keeps
  // the value, the font size it's drawn at, its position, and the parent el.
  const numbers = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let tn;
  while ((tn = walker.nextNode())) {
    const raw = (tn.nodeValue || "").trim();
    if (!raw) continue;
    if (!plainNumber.test(raw)) continue;
    const n = toNumber(raw);
    if (!sane(n)) continue;
    const el = tn.parentElement;
    if (!el) continue;
    const prev = (tn.previousSibling && tn.previousSibling.textContent) || "";
    const combined = (prev + " " + (el.textContent || ""));
    if (/[£$€%]/.test(combined)) continue;               // skip money / percents
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const fontSize = parseFloat(getComputedStyle(el).fontSize) || 0;
    numbers.push({ n, fontSize, top: r.top, el, slider: inSliderWidget(el) });
  }

  const climbText = (el, levels) => {
    let node = el, out = "";
    for (let i = 0; i < levels && node; i++) { out += " " + (node.textContent || ""); node = node.parentElement; }
    return out;
  };

  // Real balance numbers = plain numbers that aren't slider/axis marks.
  const real = numbers.filter((x) => !x.slider);

  // --- Strategy 1a (primary): among balance numbers whose nearby text says
  // "more points" / "points", the balance is the one drawn largest.
  const nearPoints = real
    .filter((x) => /more\s*points|points\b|pts\b/i.test(climbText(x.el, 4)))
    .sort((a, b) => b.fontSize - a.fontSize || a.top - b.top);
  if (nearPoints.length) return nearPoints[0].n;

  // --- Strategy 1b: no "points" text matched (markup differs) — take the
  // largest plain number on the page that isn't a slider mark.
  const biggest = real.slice().sort((a, b) => b.fontSize - a.fontSize || a.top - b.top);
  if (biggest.length) return biggest[0].n;

  // --- Strategy 2: an element that itself reads like "N points".
  const patterns = [
    /([\d][\d,]*)\s*(?:more\s*)?(?:points?|pts)\b/i,
    /points?\s*(?:balance)?\s*[:\-]?\s*([\d][\d,]*)/i
  ];
  const findIn = (text) => {
    if (!text) return null;
    for (const re of patterns) {
      const m = text.match(re);
      if (m) {
        const n = toNumber(m[1]);
        if (sane(n)) return n;
      }
    }
    return null;
  };
  const candidates = [];
  for (const el of document.querySelectorAll("body *")) {
    if (el.children.length > 3) continue;
    const label = [el.getAttribute("aria-label"), el.getAttribute("title"), el.innerText]
      .filter(Boolean).join(" ");
    if (!/point|pts/i.test(label)) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const n = findIn(label);
    if (n === null) continue;
    const fontSize = parseFloat(getComputedStyle(el).fontSize) || 0;
    candidates.push({ n, fontSize, top: r.top });
  }
  if (candidates.length) {
    candidates.sort((a, b) => b.fontSize - a.fontSize || a.top - b.top);
    return candidates[0].n;
  }

  // --- Strategy 3: loyalty/points-tagged containers.
  const tagged = document.querySelectorAll(
    '[class*="loyalty" i], [data-test*="loyalty" i], [data-testid*="loyalty" i], ' +
    '[class*="points-balance" i], [class*="pointsBalance" i], [data-test*="points" i], [data-testid*="points" i]'
  );
  for (const el of tagged) {
    const n = findIn(el.innerText || el.getAttribute("aria-label"));
    if (n !== null) return n;
  }
  return null;
}
"""

# Morrisons' own data feeds sometimes include the balance directly.
BALANCE_KEYS = {
    "pointsbalance", "pointbalance", "morepoints", "morepointsbalance", "currentpoints",
    "availablepoints", "totalpoints", "loyaltypoints", "loyaltypointsbalance", "balancepoints",
}
LOYALTY_URL_HINT = re.compile(r"loyalty|more-?card|morecard|points|customer|account|profile", re.I)


def find_balance_in_json(obj, url_is_loyalty: bool):
    """Look through a JSON response for something that looks like a points balance."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            k = re.sub(r"[^a-z]", "", str(key).lower())
            if k in BALANCE_KEYS or (url_is_loyalty and k in {"points", "balance"}):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return int(value)
                if isinstance(value, str) and value.replace(",", "").isdigit():
                    return int(value.replace(",", ""))
                if isinstance(value, dict):
                    inner = find_balance_in_json(value, True)
                    if inner is not None:
                        return inner
            found = find_balance_in_json(value, url_is_loyalty)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj[:50]:
            found = find_balance_in_json(item, url_is_loyalty)
            if found is not None:
                return found
    return None


# ---------------------------------------------------------- the checker ---

class MorrisonsChecker:
    def __init__(self):
        self.lock = asyncio.Lock()  # only one browser run at a time
        self.code_future: asyncio.Future | None = None
        self.last_screenshot: bytes | None = None

    def give_code(self, code: str) -> bool:
        if self.code_future and not self.code_future.done():
            self.code_future.set_result(code)
            return True
        return False

    async def _snap(self, page):
        try:
            self.last_screenshot = await page.screenshot(full_page=False)
        except Exception:
            pass

    async def _settle(self, page, seconds: float = 6):
        try:
            await page.wait_for_load_state("networkidle", timeout=seconds * 1000)
        except Exception:
            pass
        await page.wait_for_timeout(1500)

    async def _read_points(self, page, json_hits: list[int]):
        for _ in range(8):  # the header loads after the page, so try for a few seconds
            try:
                n = await page.evaluate(EXTRACT_POINTS_JS)
            except Exception:
                n = None
            if n is not None:
                return n
            if json_hits:
                return json_hits[-1]
            await page.wait_for_timeout(1000)
        return None

    async def _check_captcha(self, page):
        captcha = page.locator(
            'iframe[src*="captcha" i], iframe[title*="captcha" i], [data-captcha-provider], '
            '.ulp-captcha, #ulp-recaptcha, #ulp-hcaptcha, [class*="captcha" i]'
        )
        for i in range(await captcha.count()):
            if await captcha.nth(i).is_visible():
                await self._snap(page)
                raise NeedsAttention(
                    "Morrisons showed a captcha (a \"prove you're not a robot\" check), so the bot "
                    "can't sign in to this account by itself. Sign in once at groceries.morrisons.com "
                    "yourself, wait a few hours, then try again."
                )

    async def _error_text(self, page) -> str | None:
        err = page.locator(
            '#error-element-password, #error-element-username, #error-element-code, '
            '.ulp-input-error-message, .ulp-alert-error, [role="alert"]:not(:empty)'
        )
        for i in range(await err.count()):
            el = err.nth(i)
            if await el.is_visible():
                text = (await el.inner_text()).strip()
                if text:
                    return text
        return None

    async def _login(self, page, account, notify):
        """Go to the Morrisons login and sign in through Auth0."""
        log.info("Signing in as %s", mask_email(account["email"]))
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")
        await self._settle(page, 4)

        if "auth.morrisons.com" not in page.url:
            return  # already signed in (shouldn't happen with a fresh browser, but just in case)

        await self._fill_auth(page, account, notify)

    async def _fill_auth(self, page, account, notify):
        """Fill the Auth0 sign-in form. Assumes the page is on auth.morrisons.com."""
        await self._check_captcha(page)

        # Step 1: email
        email_box = page.locator('input[name="username"], input[type="email"]').first
        await email_box.wait_for(state="visible", timeout=20000)
        await email_box.fill(account["email"])
        await email_box.press("Enter")

        # Step 2: password
        password_box = page.locator('input[name="password"], input[type="password"]').first
        try:
            await password_box.wait_for(state="visible", timeout=20000)
        except Exception:
            await self._check_captcha(page)
            await self._snap(page)
            msg = await self._error_text(page)
            raise NeedsAttention(f"Morrisons didn't show the password box. {msg or ''}".strip())
        await self._check_captcha(page)
        await password_box.fill(account["password"])
        await password_box.press("Enter")

        # Step 3: wait to land back on the shop, entering a sign-in code if asked
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            await page.wait_for_timeout(1500)
            if "auth.morrisons.com" not in page.url:
                log.info("Signed in as %s", mask_email(account["email"]))
                return

            await self._check_captcha(page)

            code_box = page.locator(
                'input[name="code"], input[autocomplete="one-time-code"], input[name="otp"]'
            ).first
            if await code_box.count() and await code_box.is_visible():
                code = await self._ask_for_code(account, notify)
                await code_box.fill(code)
                await code_box.press("Enter")
                deadline = time.monotonic() + 60
                continue

            msg = await self._error_text(page)
            if msg:
                await self._snap(page)
                raise NeedsAttention(f"Morrisons said: \"{msg}\". Check this account's email and password.")

        await self._snap(page)
        raise NeedsAttention("Signing in took too long. Use /screenshot to see where it got stuck.")

    async def _ask_for_code(self, account, notify) -> str:
        loop = asyncio.get_running_loop()
        self.code_future = loop.create_future()
        await notify(
            f"<@{OWNER_ID}> Morrisons sent a sign-in code for **{account['label']}** "
            f"({mask_email(account['email'])}) by email or text. "
            f"Type `/code` followed by the code within {CODE_WAIT_MINUTES} minutes."
        )
        try:
            return (await asyncio.wait_for(self.code_future, CODE_WAIT_MINUTES * 60)).strip()
        except asyncio.TimeoutError:
            raise NeedsAttention(f"No code was entered in time for {account['label']}.")
        finally:
            self.code_future = None

    async def _check_one(self, context, account, notify) -> int:
        page = await context.new_page()
        json_hits: list[int] = []

        async def on_response(resp):
            try:
                if "morrisons" not in resp.url:
                    return
                if "json" not in (resp.headers.get("content-type") or ""):
                    return
                data = await resp.json()
                n = find_balance_in_json(data, bool(LOYALTY_URL_HINT.search(resp.url)))
                if n is not None:
                    json_hits.append(n)
            except Exception:
                pass

        page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
        try:
            await self._open_more_dashboard(page, account, notify)
            points = await self._read_points(page, json_hits)
            await self._snap(page)
            if points is None:
                raise NeedsAttention(
                    "Signed in, but couldn't spot the points balance on the More dashboard. "
                    "Use /screenshot and send it to Claude so the bot can be adjusted."
                )
            return points
        finally:
            await page.close()

    async def _dismiss_cookies(self, page):
        """Close the More cookie banner, choosing the privacy-preserving option."""
        labels = [
            "Accept only required", "Only required", "Reject All", "Reject all",
            "Necessary only", "Accept required", "Manage",
        ]
        for name in labels:
            try:
                btn = page.get_by_role("button", name=re.compile(name, re.I)).first
                if await btn.count() and await btn.is_visible():
                    await btn.click()
                    await page.wait_for_timeout(600)
                    return
            except Exception:
                pass
        try:
            btn = page.locator(
                'button:has-text("Accept only required"), a:has-text("Accept only required")'
            ).first
            if await btn.count() and await btn.is_visible():
                await btn.click()
                await page.wait_for_timeout(600)
        except Exception:
            pass

    async def _open_more_dashboard(self, page, account, notify):
        """Open the More dashboard (more.morrisons.com) and make sure we're signed in."""
        await page.goto(MORE_URL, wait_until="domcontentloaded")
        await self._settle(page)
        await self._dismiss_cookies(page)

        # If we're on the signed-out landing, sign in via its Log in button.
        login_btn = page.locator(
            'a:has-text("Log in"), button:has-text("Log in"), ion-button:has-text("Log in")'
        ).first
        if await login_btn.count() and await login_btn.is_visible():
            await login_btn.click()
            await self._settle(page)
            await self._dismiss_cookies(page)
            on_auth = "auth.morrisons.com" in page.url
            has_form = await page.locator(
                'input[name="username"], input[type="email"], input[name="password"], input[type="password"]'
            ).count()
            if on_auth or has_form:
                await self._fill_auth(page, account, notify)
                await self._settle(page)
            if "more.morrisons.com" not in page.url:
                await page.goto(MORE_URL, wait_until="domcontentloaded")
                await self._settle(page)
            await self._dismiss_cookies(page)

    async def check_all(self, accounts, notify) -> list[dict]:
        """Check every account in turn, in its own fresh browser session. Returns a result per account."""
        results = []
        async with self.lock:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                try:
                    for account in accounts:
                        # A brand-new context per account: no saved cookies, nothing shared or kept.
                        context = await browser.new_context(
                            locale="en-GB",
                            timezone_id="Europe/London",
                            viewport={"width": 1366, "height": 900},
                        )
                        try:
                            points = await self._check_one(context, account, notify)
                            results.append({"account": account, "points": points, "error": None})
                        except NeedsAttention as e:
                            results.append({"account": account, "points": None, "error": str(e)})
                        except Exception as e:
                            log.exception("Check failed for %s", mask_email(account["email"]))
                            results.append({"account": account, "points": None, "error": f"{e.__class__.__name__}: {e}"})
                        finally:
                            await context.close()  # drops this account's cookies immediately
                finally:
                    await browser.close()
        return results


# ------------------------------------------------------------- formatting ---

def summary_embed(results: list[dict]) -> discord.Embed:
    lines, total = [], 0
    for r in results:
        label = r["account"]["label"]
        if r["points"] is None:
            lines.append(f"⚠️ **{label}** — couldn't check")
        else:
            total += r["points"]
            fivers = r["points"] // FIVER_POINTS
            extra = f" · {fivers} Fiver{'s' if fivers != 1 else ''}" if fivers else ""
            lines.append(f"**{label}** — {r['points']:,} points{extra}")
    embed = discord.Embed(
        title="Morrisons More points",
        description="\n".join(lines),
        colour=MORRISONS_GREEN,
    )
    total_fivers = total // FIVER_POINTS
    embed.add_field(
        name="Total",
        value=f"{total:,} points across {len(results)} account{'s' if len(results) != 1 else ''}"
              + (f" · worth £{total_fivers * 5} in Fivers" if total_fivers else ""),
        inline=False,
    )
    embed.set_footer(text="Nothing was saved · checked")
    embed.timestamp = discord.utils.utcnow()
    return embed


def summary_textfile(results: list[dict]) -> discord.File:
    """A plain-text summary with each account's login and points, so you can keep track."""
    when = time.strftime("%Y-%m-%d %H:%M")
    rows = [f"Morrisons More points — checked {when}", "=" * 44, ""]
    total = 0
    for r in results:
        acc = r["account"]
        rows.append(f"{acc['label']}")
        rows.append(f"  Email:    {acc['email']}")
        rows.append(f"  Password: {acc['password']}")
        if r["points"] is None:
            rows.append(f"  Points:   could not check ({r['error']})")
        else:
            total += r["points"]
            fivers = r["points"] // FIVER_POINTS
            rows.append(f"  Points:   {r['points']:,}" + (f"  (={fivers} x £5 Fiver)" if fivers else ""))
        rows.append("")
    rows.append("-" * 44)
    rows.append(f"Total: {total:,} points across {len(results)} account(s)")
    data = ("\n".join(rows)).encode("utf-8")
    return discord.File(io.BytesIO(data), filename=f"morrisons-points-{time.strftime('%Y-%m-%d')}.txt")


# ---------------------------------------------------------------- the bot ---

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
checker = MorrisonsChecker()


def owner_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Sorry, only the bot's owner can use this.", ephemeral=True)
            return False
        return True
    return app_commands.check(predicate)


def screenshot_file():
    if not checker.last_screenshot:
        return None
    return discord.File(io.BytesIO(checker.last_screenshot), filename="morrisons.png")


class CheckForm(discord.ui.Modal, title="Check Morrisons points"):
    accounts = discord.ui.TextInput(
        label="Accounts (one per line, email:password)",
        style=discord.TextStyle.paragraph,
        placeholder="mum@example.com:password\ndad@example.com:password | junk ignored\nme@example.com:password",
        max_length=3000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            accounts = parse_accounts(str(self.accounts))
        except NeedsAttention as e:
            await interaction.response.send_message(f"⚠️ {e}", ephemeral=True)
            return

        if checker.lock.locked():
            await interaction.response.send_message(
                "A check is already running. Give it a moment and try /check again.", ephemeral=True
            )
            return

        # ephemeral = only you can see it, since it carries the logins and points
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(
            f"Checking {len(accounts)} account(s), one at a time. Nothing is saved.", ephemeral=True
        )

        async def notify(text):
            await interaction.followup.send(text, ephemeral=True)

        results = await checker.check_all(accounts, notify)
        await interaction.followup.send(
            embed=summary_embed(results), file=summary_textfile(results), ephemeral=True
        )


@tree.command(name="check", description="Enter your Morrisons accounts and check all their points")
@owner_only()
async def check_cmd(interaction: discord.Interaction):
    await interaction.response.send_modal(CheckForm())


@tree.command(name="code", description="Enter the sign-in code Morrisons sent you")
@app_commands.describe(code="The code from the Morrisons email or text")
@owner_only()
async def code_cmd(interaction: discord.Interaction, code: str):
    if checker.give_code(code):
        await interaction.response.send_message("Got it, signing in...", ephemeral=True)
    else:
        await interaction.response.send_message("I'm not waiting for a code right now.", ephemeral=True)


@tree.command(name="screenshot", description="See what the bot's browser saw on its last check")
@owner_only()
async def screenshot_cmd(interaction: discord.Interaction):
    file = screenshot_file()
    if file:
        await interaction.response.send_message("Here's the last page the bot saw:", file=file, ephemeral=True)
    else:
        await interaction.response.send_message("No screenshot yet. Run a check first.", ephemeral=True)


# ---------------------------------------------------------- button panel ---

class CodeForm(discord.ui.Modal, title="Sign-in code"):
    code = discord.ui.TextInput(
        label="Code from the Morrisons email or text",
        placeholder="e.g. 123456",
        max_length=16,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if checker.give_code(str(self.code)):
            await interaction.response.send_message("Got it, signing in...", ephemeral=True)
        else:
            await interaction.response.send_message("I'm not waiting for a code right now.", ephemeral=True)


async def _deny_if_not_owner(interaction: discord.Interaction) -> bool:
    if interaction.user.id != OWNER_ID:
        await interaction.response.send_message("Sorry, only the bot's owner can use this.", ephemeral=True)
        return True
    return False


class PanelView(discord.ui.View):
    """Persistent panel of buttons. custom_ids are fixed so the buttons keep
    working after the bot restarts (registered via client.add_view)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Check points", style=discord.ButtonStyle.success,
                       emoji="🟢", custom_id="morrisons:check")
    async def check_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await _deny_if_not_owner(interaction):
            return
        await interaction.response.send_modal(CheckForm())

    @discord.ui.button(label="Last screenshot", style=discord.ButtonStyle.secondary,
                       emoji="🖼️", custom_id="morrisons:screenshot")
    async def screenshot_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await _deny_if_not_owner(interaction):
            return
        file = screenshot_file()
        if file:
            await interaction.response.send_message("Here's the last page the bot saw:", file=file, ephemeral=True)
        else:
            await interaction.response.send_message("No screenshot yet. Run a check first.", ephemeral=True)

    @discord.ui.button(label="Enter code", style=discord.ButtonStyle.secondary,
                       emoji="🔑", custom_id="morrisons:code")
    async def code_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await _deny_if_not_owner(interaction):
            return
        await interaction.response.send_modal(CodeForm())


def panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="Morrisons More points",
        description=(
            "Tap a button to use the bot. Nothing is ever saved.\n\n"
            "🟢 **Check points** — enter your accounts and check every balance\n"
            "🖼️ **Last screenshot** — see the last page the bot's browser saw\n"
            "🔑 **Enter code** — submit a sign-in code when the bot asks for one"
        ),
        colour=MORRISONS_GREEN,
    )
    embed.set_footer(text="Only the bot's owner can use these buttons.")
    return embed


@tree.command(name="panel", description="Post the Morrisons points panel with buttons")
@owner_only()
async def panel_cmd(interaction: discord.Interaction):
    # Public message so the panel stays in the channel; buttons are owner-only.
    await interaction.response.send_message(embed=panel_embed(), view=PanelView())


@tree.error
async def on_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        return  # someone other than the owner tried a command; they've already been told
    log.exception("Command error", exc_info=error)


@client.event
async def setup_hook():
    client.add_view(PanelView())  # keep panel buttons working after restarts
    if GUILD_ID:
        guild = discord.Object(id=GUILD_ID)
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)  # shows the commands in your server straight away
    await tree.sync()


@client.event
async def on_ready():
    log.info("Logged in to Discord as %s", client.user)


if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
