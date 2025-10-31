#!/bin/bash

cd /home/pi/projects/homeview || exit
source ~/python-venv/server/bin/activate
git pull origin main
pip install --upgrade -r requirements.txt
python main.py
