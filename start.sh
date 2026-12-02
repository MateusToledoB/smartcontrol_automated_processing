#!/bin/sh

echo "Iniciando worker_problema_no_equipamento..."
python interfaces/workers/problema_no_equipamento.py &

wait
