FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TA_DATA=/data
RUN pip install geopandas shapely pyogrio pyarrow pandas openpyxl duckdb fastapi "uvicorn[standard]" python-multipart "psycopg[binary]" \
 && python -c "import duckdb; c=duckdb.connect(); c.execute('INSTALL spatial; INSTALL httpfs')"
WORKDIR /app
COPY app/ /app/
RUN useradd -u 1000 -m ta && mkdir -p /data && chown ta /data && cp -r /root/.duckdb /home/ta/ && chown -R ta /home/ta/.duckdb
USER ta
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
