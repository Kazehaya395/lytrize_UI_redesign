#!/bin/bash

cd ..
cd docs/website
python3 -m http.server 0 --bind 127.0.0.1
