FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m spacy download en_core_web_sm

COPY extraction.py app.py ./

EXPOSE 5001

# gunicorn for a production-ish WSGI server; 2 workers since SpaCy's model
# load is the main memory cost and we want to keep the container light.
CMD ["gunicorn", "--bind", "0.0.0.0:5001", "--workers", "2", "--timeout", "60", "app:app"]
