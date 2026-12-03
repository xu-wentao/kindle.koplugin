/* Decode one JPEG XR container into an 8-bit Pillow-compatible image.
 *
 * jxrlib is the reference decoder. This file only selects the output format
 * that kfxlib's Python decoder produces for the formats Kindle books use:
 * gray, RGB, and RGBA. Anything else fails so the caller can keep kfxlib's
 * own decoder.
 */

#include <Python.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* Match the ANSI build of the vendored library, including its GUID linkage. */
#define __ANSI__
#include "JXRGlue.h"

#define MODE_GRAY 1
#define MODE_RGB 3
#define MODE_RGBA 4

typedef struct {
    const PKPixelFormatGUID *source;
    const PKPixelFormatGUID *output;
    int mode;
    int alpha;
} OutputChoice;

/* Only formats whose encoded JPEG/PNG matches kfxlib. kfxlib rejects the
 * RGBA container GUID used here and emits opaque JPEG, so RGBA stays on that
 * path. Every other format is rejected and decoded by kfxlib instead. */
static const OutputChoice OUTPUTS[] = {
    {&GUID_PKPixelFormat8bppGray, &GUID_PKPixelFormat8bppGray, MODE_GRAY, 0},
    {&GUID_PKPixelFormat24bppRGB, &GUID_PKPixelFormat24bppRGB, MODE_RGB, 0},
    {&GUID_PKPixelFormat24bppBGR, &GUID_PKPixelFormat24bppRGB, MODE_RGB, 0},
};

static void release_decoder(PKImageDecode *decoder, struct WMPStream *stream) {
    if (decoder != NULL) {
        decoder->fStreamOwner = 0;
        decoder->Release(&decoder);
    }
    if (stream != NULL) {
        stream->Close(&stream);
    }
}

static PyObject *decode_jxr(PyObject *self, PyObject *args) {
    const uint8_t *data = NULL;
    Py_ssize_t length = 0;
    struct WMPStream *stream = NULL;
    PKImageDecode *decoder = NULL;
    PKFormatConverter *converter = NULL;
    const PKIID *iid = NULL;
    PKPixelFormatGUID source;
    const OutputChoice *choice = NULL;
    PKRect rect;
    I32 width = 0;
    I32 height = 0;
    size_t stride;
    size_t bytes;
    uint8_t *pixels = NULL;
    PyObject *result = NULL;
    PyObject *mode = NULL;
    ERR err;

    (void)self;
    if (!PyArg_ParseTuple(args, "y#", &data, &length) || length < 0) {
        return NULL;
    }

    err = GetImageDecodeIID(".jxr", &iid);
    if (err == WMP_errSuccess) {
        err = CreateWS_Memory(&stream, (void *)data, (size_t)length);
    }
    if (err == WMP_errSuccess) {
        err = PKCodecFactory_CreateCodec(iid, (void **)&decoder);
    }
    if (err == WMP_errSuccess) {
        err = decoder->Initialize(decoder, stream);
    }
    if (err != WMP_errSuccess) {
        release_decoder(decoder, stream);
        PyErr_SetString(PyExc_ValueError, "JPEG XR container could not be opened");
        return NULL;
    }

    err = decoder->GetPixelFormat(decoder, &source);
    if (err == WMP_errSuccess) {
        err = decoder->GetSize(decoder, &width, &height);
    }
    for (size_t i = 0; err == WMP_errSuccess && i < sizeof(OUTPUTS) / sizeof(OUTPUTS[0]); i++) {
        if (IsEqualGUID(&source, OUTPUTS[i].source)) {
            choice = &OUTPUTS[i];
            break;
        }
    }
    if (err != WMP_errSuccess || choice == NULL || width <= 0 || height <= 0) {
        release_decoder(decoder, stream);
        PyErr_SetString(PyExc_ValueError, "unsupported JPEG XR pixel format");
        return NULL;
    }

    stride = (size_t)width * (size_t)choice->mode;
    if (stride > UINT32_MAX || stride > SIZE_MAX / (size_t)height) {
        release_decoder(decoder, stream);
        PyErr_SetString(PyExc_OverflowError, "JPEG XR image is too large");
        return NULL;
    }
    bytes = stride * (size_t)height;
    pixels = malloc(bytes);
    if (pixels == NULL) {
        release_decoder(decoder, stream);
        return PyErr_NoMemory();
    }

    decoder->WMP.wmiSCP.uAlphaMode = (U8)choice->alpha;
    err = PKCodecFactory_CreateFormatConverter(&converter);
    if (err == WMP_errSuccess) {
        err = PKFormatConverter_Initialize(converter, decoder, NULL, *choice->output);
    }
    if (err == WMP_errSuccess) {
        rect.X = 0;
        rect.Y = 0;
        rect.Width = width;
        rect.Height = height;
        err = PKFormatConverter_Copy(converter, &rect, pixels, (U32)stride);
    }
    if (converter != NULL) {
        PKFormatConverter_Release(&converter);
    }
    release_decoder(decoder, stream);
    if (err != WMP_errSuccess) {
        free(pixels);
        PyErr_SetString(PyExc_ValueError, "JPEG XR decode failed");
        return NULL;
    }

    mode = PyUnicode_FromString(choice->mode == MODE_GRAY ? "L" :
                                choice->mode == MODE_RGB ? "RGB" : "RGBA");
    if (mode != NULL) {
        result = Py_BuildValue("(iiNiy#)", (int)width, (int)height, mode, choice->mode, pixels, (Py_ssize_t)bytes);
    }
    free(pixels);
    return result;
}

static PyMethodDef methods[] = {
    {"decode", decode_jxr, METH_VARARGS, "Decode one JPEG XR image to 8-bit pixels."},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "_jxr",
    "Native JPEG XR decode for Kindle image resources.",
    -1,
    methods,
};

PyMODINIT_FUNC PyInit__jxr(void) {
    return PyModule_Create(&module);
}
