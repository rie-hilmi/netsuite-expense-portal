#!/bin/sh
# Roles: web | worker | release | manage <args>
set -e
case "$1" in
  web)
    exec gunicorn config.wsgi:application \
      --bind "0.0.0.0:${PORT:-8000}" \
      --workers "${WEB_CONCURRENCY:-3}" \
      --timeout "${GUNICORN_TIMEOUT:-60}" \
      --access-logfile - --error-logfile -
    ;;
  worker)
    # Background jobs: NetSuite pushes, emails, schedules (see README).
    exec python manage.py qcluster
    ;;
  release)
    # Run once per deploy, before new web/worker instances start.
    python manage.py migrate --noinput
    exec python manage.py setup_schedules
    ;;
  manage)
    shift
    exec python manage.py "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
