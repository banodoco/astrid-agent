'use strict';
// Permit local IPC used by tsx; refuse IP sockets and DNS in Node children.
const net = require('node:net');
const dns = require('node:dns');
const dgram = require('node:dgram');
const original = net.Socket.prototype.connect;
net.Socket.prototype.connect = function (...args) {
  const first = Array.isArray(args[0]) ? args[0][0] : args[0];
  const local = typeof first === 'string' && first.startsWith('/') ||
    first && typeof first === 'object' && typeof first.path === 'string';
  if (!local) throw new Error('app-open network denied');
  return original.apply(this, args);
};
const deny = () => { throw new Error('app-open network denied'); };
for (const object of [dns, dns.promises, dns.Resolver.prototype, dns.promises.Resolver.prototype]) {
  for (const key of Object.getOwnPropertyNames(object)) {
    if (key === 'lookup' || key === 'lookupService' || key === 'reverse' || key.startsWith('resolve')) {
      if (typeof object[key] === 'function') object[key] = deny;
    }
  }
}
dgram.createSocket = deny;
