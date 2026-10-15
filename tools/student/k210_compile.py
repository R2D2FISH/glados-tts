"""Compile one K210-layout ONNX network with nncase 1.9 (run in the nncase-k210 env).

    ~/miniconda3/envs/nncase-k210/bin/python tools/student/k210_compile.py model.onnx dump_dir

Shapes are inferred with onnxsim first (nncase 1.x needs value info for every tensor); uint8 PTQ on
random calibration data, which is enough for a size/placement check, not for audio quality.
"""
import sys, os, numpy as np, onnx, nncase
src, outdir = sys.argv[1], sys.argv[2]
m = onnx.load(src)
import onnxsim
m, ok = onnxsim.simplify(m)
m = onnx.shape_inference.infer_shapes(m)
print('simplified', ok)
src_bytes = m.SerializeToString()
shape = [d.dim_value for d in m.graph.input[0].type.tensor_type.shape.dim]
print('input', shape, 'opset', m.opset_import[0].version)
co = nncase.CompileOptions()
co.target = 'k210'
co.dump_ir = True
co.dump_asm = True
co.dump_dir = outdir
co.input_type = 'float32'
co.quant_type = 'uint8'
compiler = nncase.Compiler(co)
compiler.import_onnx(src_bytes, nncase.ImportOptions())
ptq = nncase.PTQTensorOptions()
ptq.samples_count = 4
ptq.set_tensor_data(np.random.randn(4, *shape[1:]).astype(np.float32).tobytes())
compiler.use_ptq(ptq)
compiler.compile()
kmodel = compiler.gencode_tobytes()
open(os.path.join(outdir, 'frame_net.kmodel'), 'wb').write(kmodel)
print('kmodel bytes', len(kmodel))
