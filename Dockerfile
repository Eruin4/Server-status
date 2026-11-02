FROM python:3.12-alpine

WORKDIR /app
RUN pip install --no-cache-dir tinytuya==1.19.0
COPY status_dashboard.py index.html ./
COPY fonts/ ./fonts/
USER 1000:1000
EXPOSE 8080
CMD ["python3", "/app/status_dashboard.py"]
