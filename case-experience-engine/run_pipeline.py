"""python run_pipeline.py --patient_id XXX --question '...' [--demo]."""
import sys
from case_experience.cli import main
if __name__=='__main__':
    sys.argv.insert(1,'run')
    main()
