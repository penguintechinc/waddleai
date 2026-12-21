/**
 * TanStack Query hooks for the OpenShell configuration UI.
 */
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  getOpenShellFlags,
  getOpenShellConfig,
  updateOpenShellConfig,
  resetOpenShellConfig,
  getOpenShellClientProfile,
  lintOpenShellPolicy,
  getOpenShellBundles,
} from '../api/openshell';

/**
 * True only when `waddleai.openshell` is enabled for the caller's organization.
 * Fails closed: errors or missing flags read as disabled.
 * @returns {boolean}
 */
export function useOpenShellEnabled() {
  const { data } = useQuery({
    queryKey: ['openshell', 'flags'],
    queryFn: getOpenShellFlags,
    staleTime: 60_000,
    retry: false,
  });
  return data?.openshell === true;
}

/** Fetch OpenShell server configuration for the current organization. */
export function useOpenShellConfig() {
  return useQuery({
    queryKey: ['openshell', 'config'],
    queryFn: getOpenShellConfig,
    staleTime: 15_000,
  });
}

/** Save OpenShell server configuration and invalidate cached queries. */
export function useUpdateOpenShellConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateOpenShellConfig,
    onSuccess: (updated) => {
      queryClient.setQueryData(['openshell', 'config'], updated);
      queryClient.invalidateQueries({ queryKey: ['openshell', 'client-profile'] });
    },
  });
}

/** Reset OpenShell server configuration back to PenguinTech base defaults. */
export function useResetOpenShellConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: resetOpenShellConfig,
    onSuccess: (updated) => {
      queryClient.setQueryData(['openshell', 'config'], updated);
      queryClient.invalidateQueries({ queryKey: ['openshell', 'client-profile'] });
    },
  });
}

/** Fetch the penguind client bootstrap profile. */
export function useOpenShellClientProfile({ enabled = true } = {}) {
  return useQuery({
    queryKey: ['openshell', 'client-profile'],
    queryFn: getOpenShellClientProfile,
    enabled,
    staleTime: 30_000,
    retry: false,
  });
}

/** Lint an OpenShell Policy Schema v1 YAML string against the Management API. */
export function useLintOpenShellPolicy() {
  return useMutation({
    mutationFn: lintOpenShellPolicy,
  });
}

/** Fetch Foundation v0.8 OpenShell bundle metadata and flag statuses. */
export function useOpenShellBundles({ enabled = true } = {}) {
  return useQuery({
    queryKey: ['openshell', 'bundles'],
    queryFn: getOpenShellBundles,
    enabled,
    staleTime: 30_000,
    retry: false,
  });
}
