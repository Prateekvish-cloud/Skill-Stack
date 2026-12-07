web: gunicorn --worker-class gthread --workers ${WEB_CONCURRENCY:-2} --threads ${GUNICORN_THREADS:-8} --timeout 60 --keep-alive 5 --forwarded-allow-ips="*" app:app
