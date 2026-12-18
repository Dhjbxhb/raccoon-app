import * as tf from '@tensorflow/tfjs';
import { load } from 'nsfwjs/core';
import { MobileNetV2Model } from 'nsfwjs/models/mobilenet_v2';

let model;
self.onmessage = async ({ data }) => {
  try {
    if (!model) {
      if (!await tf.setBackend(data.backend)) throw new Error('Backend unavailable: ' + data.backend);
      await tf.ready();
      model = await load('MobileNetV2', { modelDefinitions: [MobileNetV2Model] });
      const backend = tf.getBackend();
      let renderer;
      if (backend === 'webgl') {
        const gl = tf.backend().getGPGPUContext().gl;
        const ext = gl.getExtension('WEBGL_debug_renderer_info');
        renderer = gl.getParameter(ext ? ext.UNMASKED_RENDERER_WEBGL : gl.RENDERER);
      }
      self.postMessage({ backend, renderer, version: tf.version.tfjs });
      return;
    }
    const start = performance.now();
    const predictions = await model.classify(data);
    if (predictions.length !== 5 || predictions.some(p => !Number.isFinite(p.probability))) {
      throw new Error('Invalid classification');
    }
    const { numTensors, numBytes } = tf.memory();
    self.postMessage({ ms: performance.now() - start, numTensors, numBytes });
  } catch (error) {
    self.postMessage({ error: String(error) });
  }
};
