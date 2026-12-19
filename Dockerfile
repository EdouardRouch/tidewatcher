FROM python:3.15-slim@sha256:5983850b940f437e4bd323858be75fbdcca783d988d0101e4de0b7f4c56d74f5

WORKDIR /app

COPY app/tidewatcher.py /app/
COPY requirements.txt /app/

RUN pip install --no-cache-dir -r requirements.txt

CMD ["python", "tidewatcher.py"]