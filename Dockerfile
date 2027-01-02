FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system hype
COPY app.py storm_watch.py fomo.py bot.py terminal.py memory.py ./
COPY migrations ./migrations
COPY test_hype.py test_storm.py ./
# Database and OpenMarketTests need a disposable TEST_DATABASE_URL.
RUN python -m unittest test_hype.FomoTests test_hype.Rules test_hype.Additional test_hype.PriceTests \
    test_hype.ScannerTests test_hype.ReviewTests test_storm && rm test_hype.py test_storm.py
USER hype
CMD ["sh","-c","exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-access-log"]
