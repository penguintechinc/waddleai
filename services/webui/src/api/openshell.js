/**
 * Typed (JSDoc) axios client for the WaddleAI OpenShell configuration API.
 */
import axios from 'axios';

const BASE = '/api/v1/openshell';

async function unwrap(promise) {
  try {
    const res = await promise;
    return res?.data;
  } catch (err) {
    throw new Error(err?.response?.data?.error || 'Request failed');
  }
}

/** Fetch resolved feature-flag status for OpenShell. */
export function getOpenShellFlags() {
  return unwrap(axios.get(`${BASE}/flags`));
}

/** Fetch the current organization's OpenShell server configuration. */
export function getOpenShellConfig() {
  return unwrap(axios.get(`${BASE}/config`));
}

/** Update (partial or full) the current organization's OpenShell server configuration. */
export function updateOpenShellConfig(payload) {
  return unwrap(axios.put(`${BASE}/config`, payload));
}

/** Reset the organization's OpenShell configuration to PenguinTech base defaults. */
export function resetOpenShellConfig() {
  return unwrap(axios.post(`${BASE}/config/reset`));
}

/** Fetch the client bootstrap profile consumed by penguind / CLI / MCP. */
export function getOpenShellClientProfile() {
  return unwrap(axios.get(`${BASE}/client-profile`));
}

/** Lint an OpenShell Policy Schema v1 YAML document (or active policy when omitted). */
export function lintOpenShellPolicy(policyYaml) {
  const body = policyYaml ? { policy_yaml: policyYaml } : {};
  return unwrap(axios.post(`${BASE}/policy/lint`, body));
}

/** Fetch Foundation v0.8 OpenShell bundle metadata and feature-flag statuses. */
export function getOpenShellBundles() {
  return unwrap(axios.get(`${BASE}/bundles`));
}
