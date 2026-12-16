FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY identity_service ./identity_service
USER 10001
EXPOSE 8001
CMD ["uvicorn", "identity_service.main:app", "--host", "0.0.0.0", "--port", "8001"]
