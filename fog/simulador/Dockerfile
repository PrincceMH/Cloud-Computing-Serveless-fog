FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
RUN pip install --no-cache-dir "paho-mqtt>=2.1,<3"
COPY simulador.py .

CMD ["python", "simulador.py"]
