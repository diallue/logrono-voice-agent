FROM python:3.12-slim

# Evita archivos .pyc, fuerza logs en tiempo real y fija zona horaria de Logroño
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Madrid

WORKDIR /app

# Dependencias mínimas del sistema: zona horaria y certificados raíz SSL
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Instala dependencias Python aprovechando la caché de capas de Docker
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Copia únicamente el código de la aplicación
COPY agent.py prompts.py ./
COPY tools/ ./tools/
COPY datos_web/ ./datos_web/
COPY analitica_y_datos/ ./analitica_y_datos/
COPY panel_administracion/ ./panel_administracion/

# Crea usuario sin privilegios y prepara directorios de escritura
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/analitica_y_datos/data /app/datos_web/conocimiento \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# Comando por defecto (sobrescrito por cada servicio en docker-compose.yml)
CMD ["uvicorn", "panel_administracion.app:app", "--host", "0.0.0.0", "--port", "8000"]