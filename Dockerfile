FROM node:22-alpine AS browser
WORKDIR /browser
COPY browser/package*.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund

FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 KF_DATA=/data
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY knownfaces/__init__.py knownfaces/models.py ./knownfaces/
RUN python -m knownfaces.models
RUN useradd --uid 10001 --create-home knownfaces && mkdir /data && chown knownfaces /data
COPY knownfaces/ ./knownfaces/
COPY LICENSE /usr/share/licenses/knownfaces/LICENSE
COPY --from=browser /browser/node_modules/@azure/msal-browser/lib/msal-browser.min.js ./knownfaces/static/msal-browser.min.js
COPY --from=browser /browser/node_modules/@azure/msal-browser/LICENSE /usr/share/licenses/msal-browser/LICENSE
# The guest extracts its build context under umask 077. Set permissions inside
# the image only, after both source and npm assets have been copied.
RUN chmod 0755 /app/knownfaces/static && chmod 0644 /app/knownfaces/static/*
USER knownfaces
EXPOSE 8093
CMD ["uvicorn","knownfaces.app:create_app","--factory","--host","0.0.0.0","--port","8093"]
