const webpack = require('../../frontend/node_modules/webpack');
const path = require('node:path');
const TerserPlugin = require('../../frontend/node_modules/terser-webpack-plugin');

webpack({
  mode: 'production',
  // The model files already contain their own Browserify module loader.
  module: { noParse: /[\\/]nsfwjs[\\/]dist[\\/]models[\\/]mobilenet_v2[\\/].*\.min\.js$/ },
  entry: './benchmark.js',
  output: { path: path.resolve('dist'), filename: 'bench.js', clean: true },
  optimization: { minimizer: [new TerserPlugin({ parallel: false })] },
  performance: { hints: false },
}, (error, stats) => {
  if (error || stats.hasErrors()) {
    console.error(error || stats.toString({ all: false, errors: true }));
    process.exitCode = 1;
  } else {
    console.log(stats.toString({ all: false, assets: true, warnings: true }));
  }
});
