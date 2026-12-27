"""
The models: BirdNET 3.0 names a sound, its geo model says which birds are likely at a place this week. Both ONNX,
Apache 2.0, named in module.json's files: the Pi fetches and checks them before the module starts.
"""
import csv, datetime, os

import numpy as np

from birds import week48

LIKELY = 0.05   # the geo model's score from which a bird is considered


def session(path, threads):
    import onnxruntime as ort
    from runtime import quiet
    quiet(ort)
    o = ort.SessionOptions()
    o.intra_op_num_threads, o.inter_op_num_threads = threads, 1
    return ort.InferenceSession(path, o, providers=['CPUExecutionProvider'])


class Engine:
    WINDOW_S = 3
    RATE = 32000

    def __init__(self, folders, lat=None, lon=None, threads=2, today=datetime.date.today):
        """folders: where the models may be, the first that has a file wins."""
        self.folders, self.threads, self.today = [folders] if isinstance(folders, str) else list(folders), threads, today
        self.model, self.birds, self.loaded, self.on, self.index = None, [], None, None, None
        self.place(lat, lon)

    def place(self, lat, lon):
        """Where the mic is, or None, None. The next load() picks the birds for it."""
        self.at = None if lat is None else (lat, lon)

    def path(self, name):
        for folder in self.folders:
            p = os.path.join(folder, name)
            if os.path.exists(p):
                return p
        raise FileNotFoundError(name)

    def load(self):
        """The model the first time, and the birds likely here when the week or the place changes."""
        if self.model is None:
            paths = [self.path(n) for n in ('labels.csv', 'geo-labels.txt', 'geo.onnx', 'acoustic.onnx')]
            # Birds only: the labels also have frogs, insects, engines and people. (index, id, scientific, common)
            with open(paths[0], newline='', encoding='utf-8') as f:
                self.birds = [(int(r['ix']), r['birdnet_id'], r['scientific_name'], r['common_name'] or r['scientific_name'])
                              for r in csv.DictReader(f) if r['taxon_group'] == 'Aves']
            self.model = session(paths[3], self.threads)
        now = (week48(self.today()), self.at)
        if now != self.loaded:
            likely = self.likely(*now)
            self.on = [b for b in self.birds if likely is None or b[1] in likely]
            self.index = np.array([b[0] for b in self.on], dtype=np.int64)
            self.loaded = now

    def likely(self, week, at):
        """The BirdNET ids likely at (lat, lon) in this week; None without a place. The two models' lists are in
        different orders, so they're joined on the id; a bird the geo model doesn't know isn't considered."""
        if at is None:
            return None
        with open(self.path('geo-labels.txt'), encoding='utf-8') as f:
            ids = [line.split('\t', 1)[0].strip() for line in f if line.strip()]
        geo = session(self.path('geo.onnx'), 1)
        p = geo.run(None, {geo.get_inputs()[0].name: np.array([[*at, week]], dtype=np.float32)})[0][0]
        if len(p) != len(ids):
            raise ValueError('The geo model and its labels don\'t match.')
        return {i for i, s in zip(ids, p) if s >= LIKELY}

    def considered(self):
        return len(self.on) if self.on is not None else None

    def scores(self, x, at_least=0.05):
        """[(scientific, common, score)] for one window of 32 kHz sound, best first. The model's outputs are 0 to 1."""
        p = self.model.run(['predictions'], {'input': x[None, :].astype(np.float32)})[0][0][self.index]
        best = np.argsort(-p)[:10]
        return [(self.on[i][2], self.on[i][3], float(p[i])) for i in best if p[i] >= at_least]
