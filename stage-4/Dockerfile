FROM python:3.12-slim

WORKDIR /app
COPY app.py api_contract.py exposure.py /app/
COPY dashboard /app/dashboard
RUN mkdir -p /data
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "/app/app.py"]
