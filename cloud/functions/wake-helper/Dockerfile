# OCI Functions Python image (FDK). Standard multi-stage pattern from the OCI docs.
FROM fnproject/python:3.11-dev AS build
WORKDIR /function
COPY requirements.txt /function/
RUN pip install --no-cache-dir --target /python -r requirements.txt

FROM fnproject/python:3.11
WORKDIR /function
COPY --from=build /python /python
ENV PYTHONPATH=/python
COPY func.py /function/func.py
ENTRYPOINT ["/python/bin/fdk", "/function/func.py", "handler"]
