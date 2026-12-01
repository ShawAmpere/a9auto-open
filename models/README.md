# External RapidOCR ONNX Models

This directory holds open-source RapidOCR PP-OCRv4 ONNX weights externalized next to the application (`models/`):

- `ch_PP-OCRv4_det_infer.onnx` (text detection)
- `ch_PP-OCRv4_rec_infer.onnx` (text recognition)
- `ch_ppocr_mobile_v2.0_cls_infer.onnx` (text direction classification)

Large `.onnx` binaries are git-ignored so the repository stays lightweight. Populate them from your installed `rapidocr-onnxruntime` package (`rapidocr_onnxruntime/models/*.onnx`), or run `build/build_exe.ps1` which copies them automatically alongside `dist/a9auto/a9auto.exe`.
