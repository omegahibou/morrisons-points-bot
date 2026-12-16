# Comes with Python, Chromium and everything Playwright needs
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .

ENV PYTHONUNBUFFERED=1
CMD ["python", "bot.py"]
