#!/bin/bash
set -euo pipefail
cd /var/www/elalto
mkdir -p logs backups
echo "===== Corte produccion 2027 $(date -Is) =====" >> logs/corte_produccion_2027.log
/var/www/elaltoenv/bin/python manage.py corte_produccion_2027 --confirmar --activar-produccion >> logs/corte_produccion_2027.log 2>&1
systemctl restart elalto
echo "===== Fin corte $(date -Is) =====" >> logs/corte_produccion_2027.log
