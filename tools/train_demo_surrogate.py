"""
train_demo_surrogate.py — builds the DEMO AI surrogate used by the "Flood lab" section.

What it does
  1. Makes a synthetic 6.4 km x 6.4 km coastal river valley (64 x 64 cells, 100 m).
     This is NOT real terrain: it only exists so the in-browser demo has something to run.
  2. Runs a small 2-D local-inertial flood solver (Bates et al., 2010) for a few hundred
     storms: rain peak (mm/h), storm-surge peak (m), river inflow peak (m3/s).
  3. Trains a small neural network (PCA + MLP) that maps the 3 storm numbers to the
     maximum flood-depth map, and checks it on storms it never saw.
  4. Writes  assets/models/demo-surrogate.onnx   (the network, run in the browser by ONNX Runtime Web)
             assets/models/demo-surrogate.json   (terrain, input ranges, test scores, preset storms)

Swap in your own model
  Export your trained network (e.g. PyTorch FNO / AI-LSM) with torch.onnx.export, write a
  matching .json (same keys as below: grid, dem, mask, inputs, presets) and point
  content/lab.yml -> surrogate.model / surrogate.meta at the new files.

Run:  python tools/train_demo_surrogate.py        (needs numpy, scikit-learn, onnx, onnxruntime)
"""
import json, time, pathlib
from concurrent.futures import ProcessPoolExecutor
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "models"
N, DX, G = 64, 100.0, 9.81
T_END, RAIN_DUR = 6 * 3600.0, 3 * 3600.0
INFIL = 15.0                                      # constant infiltration loss, mm/h
INPUTS = [  # id, unit, min, max, default
    ("rain", "mm/h", 0.0, 120.0, 60.0),
    ("surge", "m", 0.0, 4.0, 1.5),
    ("river", "m³/s", 0.0, 1500.0, 400.0),
]
RNG = np.random.default_rng(20261204)


# ----------------------------------------------------------------------------- terrain
def make_terrain():
    r, c = np.mgrid[0:N, 0:N].astype(float)
    inland = 1 - r / (N - 1)                      # 1 at the north edge, 0 at the coast
    z = 0.4 + 16 * inland ** 1.4
    xc = 30 + 7 * np.sin(r / 8.5) + 3 * np.sin(r / 3.7)   # meandering river centre line
    d = np.abs(c - xc)
    z -= (3.5 + 3 * inland) * np.exp(-(d / 9) ** 2)       # valley
    z -= 2.6 * (d < 1.6)                                    # channel
    z -= 1.3 * np.exp(-(((r - 52) / 4.5) ** 2 + ((c - 47) / 5.5) ** 2))   # low-lying town
    dune = (r >= N - 8) & (r <= N - 7) & (d > 3) & ~((c > 12) & (c < 15))
    z += 1.6 * dune
    k = np.exp(-((np.arange(-6, 7)) / 3.0) ** 2); k /= k.sum()
    noise = RNG.normal(0, 1, (N, N))
    for ax in (0, 1):
        noise = np.apply_along_axis(lambda v: np.convolve(v, k, mode="same"), ax, noise)
    z += 2.2 * noise / noise.std() * inland ** 0.7
    sea = r >= N - 5
    z[sea] = -2.5
    chan = d < 1.6
    return z.astype(np.float64), sea, chan, xc


Z, SEA, CHAN, XC = make_terrain()
LAND = ~SEA
INFLOW = np.where(CHAN[0])[0]                     # river enters through the north edge
MANN = np.where(CHAN, 0.03, 0.045)


# ----------------------------------------------------------------------------- solver
def simulate(rain_mmh, surge_m, river_q):
    z = Z
    h = np.zeros((N, N)); qx = np.zeros((N, N + 1)); qy = np.zeros((N + 1, N))
    hmax = np.zeros((N, N)); t = 0.0
    n2x = (0.5 * (MANN[:, 1:] + MANN[:, :-1])) ** 2
    n2y = (0.5 * (MANN[1:, :] + MANN[:-1, :])) ** 2
    while t < T_END:
        S = surge_m * np.sin(np.pi * min(t, T_END) / T_END)               # surge hydrograph, peak at 3 h
        h[SEA] = np.maximum(0.0, S - z[SEA])
        eta = z + h
        dt = min(30.0, 0.7 * DX / np.sqrt(G * max(h.max(), 0.05)))
        # x faces
        hf = np.maximum(eta[:, 1:], eta[:, :-1]) - np.maximum(z[:, 1:], z[:, :-1])
        hf = np.maximum(hf, 0.0)
        q = qx[:, 1:-1]
        q = (q - G * hf * dt * (eta[:, 1:] - eta[:, :-1]) / DX) / (1 + G * dt * n2x * np.abs(q) / np.maximum(hf, 1e-3) ** (7 / 3))
        qx[:, 1:-1] = np.where(hf > 1e-3, q, 0.0)
        # y faces
        hf = np.maximum(eta[1:, :], eta[:-1, :]) - np.maximum(z[1:, :], z[:-1, :])
        hf = np.maximum(hf, 0.0)
        q = qy[1:-1, :]
        q = (q - G * hf * dt * (eta[1:, :] - eta[:-1, :]) / DX) / (1 + G * dt * n2y * np.abs(q) / np.maximum(hf, 1e-3) ** (7 / 3))
        qy[1:-1, :] = np.where(hf > 1e-3, q, 0.0)
        # river inflow at the north edge (triangular hydrograph, peak at 2 h)
        Q = river_q * max(0.0, 1 - abs(t - 7200.0) / 7200.0)
        qy[0, INFLOW] = Q / (DX * len(INFLOW))
        # rain (triangular hyetograph, peak at 1.5 h, 3 h long)
        R = max(0.0, rain_mmh * max(0.0, 1 - abs(t - RAIN_DUR / 2) / (RAIN_DUR / 2)) - INFIL) / 1000 / 3600
        dh = dt * ((qx[:, :-1] - qx[:, 1:]) + (qy[:-1, :] - qy[1:, :])) / DX + R * dt
        h = np.maximum(h + dh, 0.0)
        hmax = np.maximum(hmax, h)
        t += dt
    hmax[SEA] = 0.0
    return hmax


def run(x):
    return simulate(*x)


# ----------------------------------------------------------------------------- network
def train(X, Y, n_pc=24):
    from sklearn.decomposition import PCA
    from sklearn.neural_network import MLPRegressor
    mu, sd = X.mean(0), X.std(0)
    pca = PCA(n_components=n_pc, random_state=0).fit(Y)
    C = pca.transform(Y)
    cm, cs = C.mean(0), C.std(0)
    mlp = MLPRegressor(hidden_layer_sizes=(64, 64), activation="relu", alpha=1e-4,
                       learning_rate_init=2e-3, max_iter=6000, tol=1e-7, n_iter_no_change=200,
                       random_state=0).fit((X - mu) / sd, (C - cm) / cs)
    return dict(mu=mu, sd=sd, pca=pca, cm=cm, cs=cs, mlp=mlp)


def predict(m, X):
    c = m["mlp"].predict((X - m["mu"]) / m["sd"]) * m["cs"] + m["cm"]
    return np.maximum(m["pca"].inverse_transform(c), 0.0) * LAND.ravel()


def to_onnx(m, path):
    import onnx
    from onnx import helper as H, TensorProto as TP, numpy_helper as NH
    f = lambda a: np.asarray(a, dtype=np.float32)
    W = m["mlp"].coefs_, m["mlp"].intercepts_
    inits = [NH.from_array(f(m["mu"]).reshape(1, -1), "mu"), NH.from_array(f(m["sd"]).reshape(1, -1), "sd")]
    nodes = [H.make_node("Sub", ["inputs", "mu"], ["x0"]), H.make_node("Div", ["x0", "sd"], ["x1"])]
    cur = "x1"
    for i, (w, b) in enumerate(zip(*W)):
        inits += [NH.from_array(f(w), f"W{i}"), NH.from_array(f(b), f"b{i}")]
        nodes += [H.make_node("MatMul", [cur, f"W{i}"], [f"m{i}"]), H.make_node("Add", [f"m{i}", f"b{i}"], [f"a{i}"])]
        cur = f"a{i}"
        if i < len(W[0]) - 1:
            nodes.append(H.make_node("Relu", [cur], [f"r{i}"])); cur = f"r{i}"
    inits += [NH.from_array(f(m["cs"]), "cs"), NH.from_array(f(m["cm"]), "cm"),
              NH.from_array(f(m["pca"].components_), "P"), NH.from_array(f(m["pca"].mean_), "Pm"),
              NH.from_array(f(LAND.ravel()), "mask"), NH.from_array(np.array([-1, N, N], dtype=np.int64), "shape")]
    nodes += [H.make_node("Mul", [cur, "cs"], ["c0"]), H.make_node("Add", ["c0", "cm"], ["c1"]),
              H.make_node("MatMul", ["c1", "P"], ["y0"]), H.make_node("Add", ["y0", "Pm"], ["y1"]),
              H.make_node("Relu", ["y1"], ["y2"]), H.make_node("Mul", ["y2", "mask"], ["y3"]),
              H.make_node("Reshape", ["y3", "shape"], ["depth"])]
    g = H.make_graph(nodes, "demo_flood_surrogate", [H.make_tensor_value_info("inputs", TP.FLOAT, ["batch", len(INPUTS)])],
                     [H.make_tensor_value_info("depth", TP.FLOAT, ["batch", N, N])], inits)
    model = H.make_model(g, opset_imports=[H.make_opsetid("", 17)], producer_name="WL demo surrogate")
    model.ir_version = 8
    onnx.checker.check_model(model)
    onnx.save(model, path)


def scores(P, Y):
    wet = (Y > 0.05) | (P > 0.05)
    rmse = np.sqrt(np.mean((P - Y)[wet] ** 2))
    a, b = P > 0.1, Y > 0.1
    csi = (a & b).sum() / max(1, (a | b).sum())
    return float(rmse), float(csi)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    lo = np.array([i[2] for i in INPUTS]); hi = np.array([i[3] for i in INPUTS])
    n = 360
    # Latin hypercube over the three storm numbers
    X = np.stack([(RNG.permutation(n) + RNG.random(n)) / n for _ in INPUTS], 1) * (hi - lo) + lo
    t0 = time.time()
    with ProcessPoolExecutor() as ex:
        Y = np.stack([y.ravel() for y in ex.map(run, X, chunksize=8)])
    sim_s = (time.time() - t0) / n * (ex._max_workers or 1)
    print(f"{n} simulations, {sim_s:.2f} s each")
    idx = RNG.permutation(n); te, tr = idx[: n // 5], idx[n // 5:]
    m = train(X[tr], Y[tr])
    rmse, csi = scores(predict(m, X[te]), Y[te])
    print(f"held-out storms: RMSE {rmse*100:.1f} cm on wet cells, CSI(0.1 m) {csi:.3f}")
    to_onnx(m, OUT / "demo-surrogate.onnx")
    import onnxruntime as ort
    s = ort.InferenceSession(str(OUT / "demo-surrogate.onnx"))
    po = s.run(None, {"inputs": X[te].astype(np.float32)})[0].reshape(len(te), -1)
    print("onnx vs sklearn max diff:", float(np.abs(po - predict(m, X[te])).max()))
    presets = [("rain", [110, 0.4, 250]), ("surge", [15, 3.6, 150]), ("compound", [85, 2.6, 1200])]
    pres = []
    for pid, v in presets:
        y = simulate(*v)
        p = s.run(None, {"inputs": np.array([v], np.float32)})[0][0]
        r_, c_ = scores(p.ravel()[None], y.ravel()[None])
        pres.append({"id": pid, "values": v, "solver": np.round(y.ravel() * 100).astype(int).tolist(),
                     "rmse_cm": round(r_ * 100, 1), "csi": round(c_, 3)})
        print(pid, f"RMSE {r_*100:.1f} cm  CSI {c_:.3f}")
    meta = {
        "about": "Demo surrogate on a synthetic 6.4 km coastal river valley (not real terrain). Built by tools/train_demo_surrogate.py.",
        "grid": {"n": N, "dx_m": DX},
        "dem": np.round(Z, 2).ravel().tolist(),
        "mask": LAND.ravel().astype(int).tolist(),
        "inputs": [{"id": i, "unit": u, "min": a, "max": b, "value": d} for i, u, a, b, d in INPUTS],
        "output": {"name": "depth", "unit": "m", "what": "maximum flood depth over a 6-hour storm"},
        "metrics": {"n_train": int(len(tr)), "n_test": int(len(te)), "rmse_cm": round(rmse * 100, 1), "csi": round(csi, 3),
                    "solver_seconds": round(sim_s, 2)},
        "presets": pres,
    }
    (OUT / "demo-surrogate.json").write_text(json.dumps(meta, separators=(",", ":")))
    print("wrote", OUT / "demo-surrogate.onnx", (OUT / "demo-surrogate.onnx").stat().st_size, "bytes")
