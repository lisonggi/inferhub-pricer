#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容入口：等价于 `python -m inferhub_pricer.webapp`。"""
import sys

from inferhub_pricer.webapp import main

if __name__ == "__main__":
    sys.exit(main())
