FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    TRAINING_DATABASE=/data/training.sqlite HF_HOME=/data/huggingface
WORKDIR /app
RUN groupadd --system training && useradd --system --gid training training \
    && install -d -o training -g training /data
COPY requirements-moirai.txt requirements-hosted.txt ./
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.4.1 \
    && pip install --no-cache-dir -r requirements-hosted.txt
COPY . .
USER training
EXPOSE 10000
CMD ["sh", "-c", "python production.py init && exec gunicorn --bind 0.0.0.0:${PORT:-10000} --workers 1 --threads 4 --timeout 180 'production:create_app()'"]
