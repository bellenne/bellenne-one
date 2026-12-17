FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /one
COPY apps/proof/requirements.txt /tmp/one-requirements.txt
COPY apps/designer/requirements.txt /tmp/designer-requirements.txt
RUN pip install --no-cache-dir -r /tmp/one-requirements.txt -r /tmp/designer-requirements.txt
COPY apps/designer/app apps/designer/app
COPY apps/proof/app/amocrm.py apps/proof/app/yandex_disk.py apps/proof/app/
COPY apps/proof/app/services.py apps/proof/app/config.py apps/proof/app/security.py apps/proof/app/database.py apps/proof/app/models.py apps/proof/app/
COPY apps/shell/app/templates/base.html apps/shell/app/templates/base.html
COPY apps/pulse/app/templates/icons.html apps/pulse/app/templates/icons.html
RUN adduser --system --group designer && mkdir -p /data && chown designer:designer /data
USER designer
FROM base AS test
COPY apps/designer/tests apps/designer/tests
CMD ["python","-m","unittest","discover","-s","apps/designer/tests","-v"]
FROM base AS runtime
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz', timeout=3)"
CMD ["uvicorn","apps.designer.app.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
