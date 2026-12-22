"""Drop preload in a new native process before importing any CUDA client."""
import os
import sys

if __name__=='__main__':
    flag,*args=sys.argv[1:]
    if flag not in ('--native','--ketris'):raise SystemExit('expected --native or --ketris')
    env=dict(os.environ)
    if flag=='--native':
        env={k:v for k,v in env.items() if k!='LD_PRELOAD' and not k.startswith('BLESS_')}
        env['CUDA_MPS_ACTIVE_THREAD_PERCENTAGE']='100'
    os.execve(sys.executable,[sys.executable,'-m','gpu_util.worker',*args],env)
