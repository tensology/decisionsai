// One pull, one bounded operation, one reply. No checkout, shell, files or credentials.
'use strict'
const os = require('node:os')
const crypto = require('node:crypto')
const readline = require('node:readline')
const hash = s => crypto.createHash('sha256').update(s).digest('hex')
const send = message => process.stdout.write(JSON.stringify(message) + '\n')
const endpoint = 'http://127.0.0.1:11434/api/'
async function ollama(path, body, timeout) {
  const res = await fetch(endpoint + path, {
    method: body ? 'POST' : 'GET', redirect: 'error', signal: AbortSignal.timeout(timeout),
    headers: {'Content-Type':'application/json'}, body: body && JSON.stringify(body)
  })
  if (!res.ok) throw Error('local model unavailable')
  return res.json()
}
async function main() {
  const models = {'builtin':'v1'}
  const loaded = ['builtin']
  if (process.argv.includes('--inference')) {
    try {
      for (const m of (await ollama('tags', null, 1200)).models) {
        if (!/cloud/i.test(m.name) && m.digest) models[m.name] = m.digest
      }
      for (const m of (await ollama('ps', null, 1200)).models) {
        if (models[m.name] === m.digest) loaded.push(m.name)
      }
    } catch { /* offline models remain unavailable */ }
  }
  const env = process.platform + '-' + process.arch
  const runtime = process.version
  send({request:'pull', env, runtime, models, loaded,
    memory:Math.floor(Math.min(os.freemem(), process.availableMemory?.() || Infinity)/1048576),
    slots:Math.min(os.availableParallelism(), 4), queue:Math.ceil(os.loadavg()[0])})
  const lines = readline.createInterface({input:process.stdin})
  lines.on('close', () => process.exit(0))
  for await (const line of lines) {
    const job = JSON.parse(line)
    if (job.ack) return
    if (job.env !== env || job.runtime !== runtime || models[job.model] !== job.version ||
        job.operations.length !== 1 || hash(job.input) !== job.input_digest ||
        Buffer.byteLength(job.input) > job.limits.bytes) throw Error('invalid grant')
    const data = JSON.parse(job.input)
    let output
    switch (job.operations[0]) {
      case 'trim-whitespace':
        output = data.text.replace(/[ \t]+(?=\r?\n|$)/g, '')
        break
      case 'json-test':
        output = JSON.stringify(Object.hasOwn(JSON.parse(data.text), data.field))
        break
      case 'local-inference': {
        const info = await ollama('show', {model:job.model}, 2000)
        if (!info.model_info || info.remote_host || info.remote_model) throw Error('not local')
        const response = await ollama('generate', {model:job.model, prompt:data.text,
          stream:false, options:{num_predict:job.limits.tokens, temperature:0}}, job.limits.seconds*1000)
        if (response.model !== job.model || !response.done || response.done_reason === 'length' ||
            !(response.eval_count <= job.limits.tokens)) throw Error('unexpected inference')
        const tags = await ollama('tags', null, 1200)
        if (!tags.models.some(m => m.name === job.model && m.digest === job.version)) throw Error('version changed')
        output = response.response
        break
      }
      default: throw Error('operation unavailable')
    }
    if (Buffer.byteLength(output) > job.limits.bytes) throw Error('oversized artifact')
    send({attempt:job.attempt, generation:job.generation, input_digest:job.input_digest,
          destination:job.destination, env, runtime, model:job.model, version:job.version,
          output, digest:hash(output)})
    // The coordinator persists the result before acknowledging it.
    const next = await lines[Symbol.asyncIterator]().next()
    if (!next.done && JSON.parse(next.value).ack !== job.attempt) throw Error('wrong acknowledgement')
    return
  }
}
setTimeout(() => process.exit(2), 65000).unref()
main().catch(() => process.exit(1))
