# The build context is assembled from bundled sources, never from a user repository.
ARG WORKER_BASE=scratch
ARG DATABASE_BASE=scratch
FROM ${DATABASE_BASE} AS database
COPY *.sql /docker-entrypoint-initdb.d/

FROM ${WORKER_BASE} AS worker
COPY actors.py control.py /app/
RUN cat /app/actors.py /app/control.py > /app/worker.py
USER 65534:65534
ENTRYPOINT ["python3", "-I", "-B", "-u", "/app/worker.py"]
