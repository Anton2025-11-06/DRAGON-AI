#!/bin/bash
docker compose -f docker-compose.ui.yml down
docker compose -f docker-compose.backend.yml down
docker compose -f docker-compose.backend.yml up -d
docker compose -f docker-compose.ui.yml up -d 