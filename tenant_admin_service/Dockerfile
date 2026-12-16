FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN mkdir -p /var/lib/afd/logos && chown -R 10001:10001 /var/lib/afd
COPY app ./app
COPY tenant_admin_service ./tenant_admin_service
USER 10001
EXPOSE 8002
CMD ["uvicorn", "tenant_admin_service.main:app", "--host", "0.0.0.0", "--port", "8002"]
