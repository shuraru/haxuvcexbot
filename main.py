#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Точка входа для хостингов, которые ищут main.py (Bothost и подобные).
import asyncio
from video_bot import main

if __name__ == "__main__":
    asyncio.run(main())
