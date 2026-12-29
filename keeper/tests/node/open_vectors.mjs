// What a Node client has to do, written from docs/protocol.md with node:crypto alone, and run
// against vectors/protocol.json: prove a request, check a reply, open the keys in it.
//
// Usage: node open_vectors.mjs VECTORS.json      (exit 0 when every vector comes out right)

import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { readFileSync } from 'node:fs';

const vectors = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const sha256 = (data) => crypto.createHash('sha256').update(data).digest();
const hmac = (key, data) => crypto.createHmac('sha256', key).update(data).digest();

// --- context strings ---------------------------------------------------------------------------

const context = (...parts) => Buffer.from(JSON.stringify(['mail-verdict', ...parts]));
for (const { parts, utf8 } of vectors.context) assert.equal(context(...parts).toString(), utf8);

// --- the shared-secret gate --------------------------------------------------------------------

function mac(secret, ...parts) {
  const made = crypto.createHmac('sha256', secret);
  for (const part of parts) made.update(sha256(part));
  return made.digest('hex');
}
const gate = vectors.shared_secret_gate;
assert.equal(mac(gate.secret, 'request', gate.path, gate.request), gate.request_mac);
assert.equal(mac(gate.secret, 'reply', gate.request, `${gate.status}${gate.reply}`), gate.reply_mac);

// --- a key pair of one's own, and its public half ----------------------------------------------

const der = (prefix, raw) => Buffer.concat([Buffer.from(prefix, 'hex'), raw]);
const mlkemPrivate = (seed) =>
  crypto.createPrivateKey({
    key: der('3054020100300b060960864801650304040204428040', seed),
    format: 'der',
    type: 'pkcs8',
  });
const x25519Private = (raw) =>
  crypto.createPrivateKey({ key: der('302e020100300506032b656e04220420', raw), format: 'der', type: 'pkcs8' });
const x25519Public = (raw) =>
  crypto.createPublicKey({ key: der('302a300506032b656e032100', raw), format: 'der', type: 'spki' });
const rawPublic = (privateKey, length) =>
  crypto.createPublicKey(privateKey).export({ format: 'der', type: 'spki' }).subarray(-length);

const keys = vectors.keys;
const mlkem = mlkemPrivate(Buffer.from(keys.recipient.mlkem_seed, 'hex'));
const x25519 = x25519Private(Buffer.from(keys.recipient.x25519_private, 'hex'));
const ownX25519 = rawPublic(x25519, 32);
const publicHalf = Buffer.concat([rawPublic(mlkem, 1184), ownX25519]);
assert.equal(publicHalf.toString('base64'), keys.recipient.public);

// --- opening a sealed answer: X-Wing, then HPKE base mode (RFC 9180) ---------------------------

const suite = Buffer.from('48504b45647a00010003', 'hex'); // "HPKE", KEM 0x647a, KDF 1, AEAD 3
const labeled = (label, data) => Buffer.concat([Buffer.from('HPKE-v1'), suite, Buffer.from(label), data]);
const extract = (salt, label, input) => hmac(salt.length ? salt : Buffer.alloc(32), labeled(label, input));
function expand(key, label, info, length) {
  const size = Buffer.alloc(2);
  size.writeUInt16BE(length);
  const block = hmac(key, Buffer.concat([size, labeled(label, info), Buffer.from([1])]));
  return block.subarray(0, length);
}

function open(sealed, info) {
  const mlkemCiphertext = sealed.subarray(0, 1088);
  const theirX25519 = sealed.subarray(1088, 1120);
  const ciphertext = sealed.subarray(1120);
  const fromMlkem = crypto.decapsulate(mlkem, mlkemCiphertext);
  const fromX25519 = crypto.diffieHellman({ privateKey: x25519, publicKey: x25519Public(theirX25519) });
  const shared = crypto
    .createHash('sha3-256')
    .update(Buffer.concat([fromMlkem, fromX25519, theirX25519, ownX25519, Buffer.from('\\.//^\\')]))
    .digest();
  const none = Buffer.alloc(0);
  const schedule = Buffer.concat([
    Buffer.from([0]),
    extract(none, 'psk_id_hash', none),
    extract(none, 'info_hash', info),
  ]);
  const secret = extract(shared, 'secret', none);
  const key = expand(secret, 'key', schedule, 32);
  const nonce = expand(secret, 'base_nonce', schedule, 12);
  const cipher = crypto.createDecipheriv('chacha20-poly1305', key, nonce, { authTagLength: 16 });
  cipher.setAuthTag(ciphertext.subarray(-16));
  const plain = Buffer.concat([cipher.update(ciphertext.subarray(0, -16)), cipher.final()]);
  return { shared, key, nonce, plain };
}

const info = context('hand-over', sha256(keys.header).toString('hex'));
assert.equal(info.toString(), keys.info);
const opened = open(Buffer.from(keys.sealed, 'base64'), info);
assert.equal(opened.shared.toString('hex'), keys.shared_secret);
assert.equal(opened.key.toString('hex'), keys.key);
assert.equal(opened.nonce.toString('hex'), keys.base_nonce);
const handed = keys.keys.map((_, index) => opened.plain.subarray(index * 32, index * 32 + 32).toString('hex'));
assert.deepEqual(handed, keys.keys);

// The answer of the gate vector is the same exchange: its body carries what was just opened.
const answer = JSON.parse(gate.reply);
assert.equal(answer.keys, keys.header);
assert.equal(answer.sealed, keys.sealed);

// A message changed on the way does not open.
const changed = Buffer.from(keys.sealed, 'base64');
changed[changed.length - 1] ^= 1;
assert.throws(() => open(changed, info));

console.log('every vector opens');
