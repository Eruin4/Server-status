FROM python:3.12-alpine

WORKDIR /app
RUN pip install --no-cache-dir tinytuya==1.19.0
COPY status_dashboard.py gpu_metrics.py index.html ./
COPY fonts/ ./fonts/
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=3 CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).close()"
CMD ["python3", "/app/status_dashboard.py"]
