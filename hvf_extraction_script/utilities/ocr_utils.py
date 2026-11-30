"""
Use AWS rekognition detect_text engine
"""
import io
from cmath import isclose
from collections import defaultdict
from operator import attrgetter
from typing import ClassVar

from PIL import Image

from hvf_extraction_script.utilities.image_utils import Image_Utils
from hvf_extraction_script.utilities.regex_utils import Regex_Utils


class RekognitionText:
    def __init__(self, text_data):
        self.text = text_data.get("DetectedText")
        self.kind = text_data.get("Type")
        self.id = text_data.get("Id")
        self.parent_id = text_data.get("ParentId")
        self.confidence = text_data.get("Confidence")
        self.geometry = text_data.get("Geometry")

    def __repr__(self) -> str:
        return f"{self.id}:{self.parent_id}:{self.kind}:{self.text}"


def columnise(texts, rel_tol=0.02) -> str:
    tops = [x.geometry["BoundingBox"]["Top"] for x in texts]
    ntops = tops[:]
    for n, top in enumerate(tops[:-1]):
        if isclose(top, tops[n + 1], rel_tol=rel_tol):
            ntops.remove(top)
    dic_lines = defaultdict(list)
    for n, top in enumerate(ntops):
        for block in texts:
            ltop = block.geometry["BoundingBox"]["Top"]
            if isclose(top, ltop, rel_tol=rel_tol):
                dic_lines[n].append(block)
            elif ltop > top:
                break

    # sort by Left within line
    res = []
    for oo in [sorted(x, key=lambda y: y.geometry["BoundingBox"]["Left"]) for x in dic_lines.values()]:  # type: ignore
        res.append(" ".join(list(map(attrgetter("text"), oo))))

    return "\n".join(res)


class Ocr_Utils:
    # Tesseract handle used by do_tesserocr (callers may swap in another handle, e.g.
    # with a different page segmentation mode)
    OCR_API_HANDLE = None

    # Cache of initialised Tesseract handles, keyed by page segmentation mode.
    # Initialising Tesseract loads its language model (~70-170 ms), so we create each
    # handle once per process instead of once or twice per report.
    _TESS_HANDLES: ClassVar[dict] = {}

    @staticmethod
    def get_tesseract_handle(psm_name="SINGLE_COLUMN"):
        from tesserocr import PSM, PyTessBaseAPI

        handle = Ocr_Utils._TESS_HANDLES.get(psm_name)
        if handle is None:
            handle = PyTessBaseAPI(psm=getattr(PSM, psm_name))
            Ocr_Utils._TESS_HANDLES[psm_name] = handle
        return handle

    @staticmethod
    def reset_tesseract_state():
        # Called at the start of each report. Clears what Tesseract's adaptive classifier
        # learned from the previous report, so results match using a fresh handle.
        for handle in Ocr_Utils._TESS_HANDLES.values():
            handle.ClearAdaptiveClassifier()

    @staticmethod
    def perform_ocr(
        img_arr, proc_img: bool = False, column: bool = True, debug_dir: str = "", rekognition=False
    ) -> str:
        if rekognition:
            return Ocr_Utils.do_rekognition(img_arr, column, debug_dir)
        else:
            return Ocr_Utils.do_tesserocr(proc_img, img_arr, column, debug_dir)

    @staticmethod
    def do_rekognition(img_arr, column, debug_dir):
        img = Image.fromarray(img_arr)
        # Imported here so boto3 is only needed when AWS Rekognition is actually used
        try:
            import boto3
        except ImportError as e:
            raise ImportError(
                "AWS Rekognition OCR needs the boto3 package (pip install boto3). "
                "Use Tesseract OCR instead if you don't have AWS set up."
            ) from e

        client = boto3.client("rekognition")
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data = buf.getvalue()
        res = client.detect_text(Image={"Bytes": data})
        texts = [x for x in [RekognitionText(text) for text in res["TextDetections"]] if x.kind == "LINE"]
        if column:
            text = columnise(texts)
        else:
            text = " ".join(
                [x.text for x in [RekognitionText(text) for text in res["TextDetections"]] if x.kind == "LINE"]
            )

        if debug_dir:
            out = Regex_Utils.temp_out(debug_dir=debug_dir)
            img.save(f"{out}.jpg")
            with open(f"{out}.txt", "w") as f:
                f.writelines(text)

        # Return extracted text:
        return text

    @staticmethod
    def do_tesserocr(proc_img, img_arr, column, debug_dir):
        if proc_img:
            # First, preprocessor the image:
            img_arr = Image_Utils.preprocess_image(img_arr, debug_dir=debug_dir)

        # Next, convert image to python PIL (because pytesseract using PIL):
        img_pil = Image.fromarray(img_arr)

        if not Ocr_Utils.OCR_API_HANDLE:
            Ocr_Utils.OCR_API_HANDLE = Ocr_Utils.get_tesseract_handle("SINGLE_COLUMN")

        Ocr_Utils.OCR_API_HANDLE.SetImage(img_pil)
        Ocr_Utils.OCR_API_HANDLE.SetSourceResolution(200)
        text: str = Ocr_Utils.OCR_API_HANDLE.GetUTF8Text()

        if debug_dir:
            out = Regex_Utils.temp_out(debug_dir=debug_dir)
            img_pil.save(f"{out}.jpg")
            with open(f"{out}.txt", "w") as f:
                f.writelines(text)

        # Return extracted text:
        return text
