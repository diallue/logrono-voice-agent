FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Madrid

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/analitica_y_datos/data /app/datos_web/conocimiento \
    && chown -R appuser:appuser /app

USER appuser

COPY --chown=appuser:appuser agent.py prompts.py ./
COPY --chown=appuser:appuser tools/ ./tools/
COPY --chown=appuser:appuser datos_web/ ./datos_web/
COPY --chown=appuser:appuser analitica_y_datos/ ./analitica_y_datos/
COPY --chown=appuser:appuser panel_administracion/ ./panel_administracion/

EXPOSE 8000

CMD ["uvicorn", "panel_administracion.app:app", "--host", "0.0.0.0", "--port", "8000"]
