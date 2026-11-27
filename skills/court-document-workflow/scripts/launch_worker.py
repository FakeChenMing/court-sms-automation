#!/usr/bin/env python3
"""Run within the same authorized stable Python interpreter as SMS monitoring."""
import os,runpy,sys
from pathlib import Path
worker=Path(__file__).with_name('workflow_worker.py')
sys.argv=[str(worker),'--max-cases','3']
if os.environ.get('COURT_WORKFLOW_SCOPE','sms')=='sms':sys.argv.append('--sms-only')
runpy.run_path(str(worker),run_name='__main__')
