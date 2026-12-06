"""Two-field categorical VAE. Run this module to reproduce training and evaluation."""
import json
from pathlib import Path
import random
import numpy as np

ROOT = Path(__file__).resolve().parent
MODEL = ROOT / 'roster_weights.npz'
SHIFTS = ('day', 'night')
NATIONS = ('Emirati', 'Filipino', 'Indian', 'Jordanian', 'Pakistani')

def reference(seed):
    nations = list(range(5)) * 8
    random.Random(seed).shuffle(nations)
    return np.column_stack((np.arange(40) % 2, nations))

def encode(rows):
    return np.column_stack((np.eye(2)[rows[:,0]], np.eye(5)[rows[:,1]]))

def softmax(x):
    e = np.exp(x - x.max(axis=1, keepdims=True))
    return e / e.sum(axis=1, keepdims=True)

def decode(p, z):
    hidden = np.tanh(z @ p['decoder'] + p['db'])
    logits = hidden @ p['out'] + p['ob']
    return hidden, softmax(logits[:,:2]), softmax(logits[:,2:])

def objective(p, x, noise):
    hidden = np.tanh(x @ p['encoder'] + p['eb'])
    mu, logvar = np.split(hidden @ p['latent'] + p['lb'], 2, axis=1)
    scale = np.exp(0.5 * logvar)
    z = mu + scale * noise
    dec, shift, nation = decode(p, z)
    prob = np.column_stack((shift, nation))
    recon = -(x * np.log(prob)).sum(axis=1)
    kl = 0.5 * (mu**2 + np.exp(logvar) - 1 - logvar).sum(axis=1)
    delta = (prob - x) / len(x)
    dh = (delta @ p['out'].T) * (1 - dec**2)
    dz = dh @ p['decoder'].T
    dl = np.column_stack((dz + mu / len(x),
                          0.5 * (dz * scale * noise + (scale**2 - 1) / len(x))))
    de = (dl @ p['latent'].T) * (1 - hidden**2)
    grads = dict(out=dec.T @ delta, ob=delta.sum(0), decoder=z.T @ dh, db=dh.sum(0),
                 latent=hidden.T @ dl, lb=dl.sum(0), encoder=x.T @ de, eb=de.sum(0))
    return (recon + kl).mean(), grads

def draw(p, rng, size, traces=None):
    z = rng.normal(size=(size,2))
    _, shift, nation = decode(p, z)
    if traces is not None:
        traces.extend(dict(z=v.tolist(), probabilities=[a.tolist(),b.tolist()])
                      for v,a,b in zip(z,shift,nation))
    def categorical(prob):
        return (rng.random((size,1)) > prob.cumsum(axis=1)[:,:-1]).sum(axis=1)
    return np.column_stack((categorical(shift), categorical(nation)))

def roster(seed, traces=None):
    rng = np.random.default_rng(seed)
    with np.load(MODEL,allow_pickle=False) as p:
        accepted = []
        counts = [0,0]
        while len(accepted)<40:
            batch=[] if traces is not None else None
            for i,(s,n) in enumerate(draw(p,rng,40,batch)):
                if counts[s]<20:
                    counts[s]+=1
                    accepted.append(((SHIFTS[s],NATIONS[n]),batch[i] if batch is not None else None))
    rng.shuffle(accepted)
    if traces is not None:
        traces.extend(trace for _,trace in accepted)
    return [profile for profile,_ in accepted]

def train(reference_fn=reference, model_path=MODEL, report_path=ROOT/"roster_evaluation.json",
          axis_names=("shift_order","nationality_order"), labels=(SHIFTS,NATIONS)):
    rng = np.random.default_rng(71)
    def dataset(seeds):
        return encode(np.concatenate([reference_fn(i) for i in seeds]))
    train_x, val = dataset(range(80)), dataset(range(80,90))
    val_noise = rng.normal(size=(len(val),2))
    p = {}
    for name,bias,i,o in [('encoder','eb',7,32),('latent','lb',32,4),
                           ('decoder','db',2,32),('out','ob',32,7)]:
        p[name]=rng.normal(0,0.15,(i,o))
        p[bias]=np.zeros(o)
    m={k:np.zeros_like(v) for k,v in p.items()}
    v={k:np.zeros_like(w) for k,w in p.items()}
    step=0
    best=float('inf')
    for epoch in range(1,51):
        for idx in np.array_split(rng.permutation(len(train_x)), int(np.ceil(len(train_x)/64))):
            step+=1
            _,grad=objective(p,train_x[idx],rng.normal(size=(len(idx),2)))
            for k,g in grad.items():
                m[k]=.9*m[k]+.1*g
                v[k]=.999*v[k]+.001*g*g
                p[k]-=.001*(m[k]/(1-.9**step))/(np.sqrt(v[k]/(1-.999**step))+1e-8)
        loss,_=objective(p,val,val_noise)
        if loss<best:
            best=loss
            best_epoch=epoch
            np.savez(model_path,**p)
    held=np.concatenate([reference_fn(i) for i in range(90,100)])
    with np.load(model_path) as weights:
        raw=np.concatenate([draw(weights,np.random.default_rng(i),len(reference_fn(0))) for i in range(1000,1010)])
    def table(a):
        return np.bincount(5*a[:,0]+a[:,1],minlength=10).reshape(2,5)
    a,b=table(held),table(raw)
    report=dict(training_rosters=80,validation_rosters=10,test_rosters=10,best_epoch=best_epoch,
                validation_loss=float(best),
                held_out_counts=a.tolist(),raw_generated_counts=b.tolist(),
                total_variation=float(abs(a/a.sum()-b/b.sum()).sum()/2))
    report.update(dict(zip(axis_names,labels)))
    report_path.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))

if __name__=='__main__':
    train()
