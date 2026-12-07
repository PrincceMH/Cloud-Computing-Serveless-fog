FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ml.py svm_trafico.py trafico.py comparacion.py ordenes.py buffer.py metricas.py fog.py \
     modelo_inicial.json modelo_svm_v0.json estado.html ./

VOLUME ["/data"]
EXPOSE 8080
CMD ["python", "fog.py"]
