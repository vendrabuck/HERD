import { useQuery, useMutation, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import type {
  DeviceTemplate,
  TemplateCreate,
  TemplateUpdate,
} from "@/types/template.types";
import type { PaginatedResponse } from "@/types/pagination.types";
import { readAgainWithoutWaiting } from "./readAgain";
import apiClient from "./client";
import { fetchAllPages } from "./paging";

async function fetchPaginatedTemplates(
  templateType?: string,
  skip = 0,
  limit = 50,
): Promise<PaginatedResponse<DeviceTemplate>> {
  const params: Record<string, string | number> = { skip, limit };
  if (templateType) params.template_type = templateType;
  const resp = await apiClient.get<PaginatedResponse<DeviceTemplate>>("/inventory/templates", {
    params,
  });
  return resp.data;
}

// Every template of `templateType` (every type when unset), across all pages
// (issue #1336).
async function fetchTemplates(
  templateType?: string,
): Promise<DeviceTemplate[]> {
  return fetchAllPages((skip, limit) => fetchPaginatedTemplates(templateType, skip, limit));
}

export async function fetchTemplate(id: string): Promise<DeviceTemplate> {
  const resp = await apiClient.get<DeviceTemplate>(`/inventory/templates/${id}`);
  return resp.data;
}

async function createTemplate(data: TemplateCreate): Promise<DeviceTemplate> {
  const resp = await apiClient.post<DeviceTemplate>("/inventory/templates", data);
  return resp.data;
}

async function updateTemplate({
  id,
  data,
}: {
  id: string;
  data: TemplateUpdate;
}): Promise<DeviceTemplate> {
  const resp = await apiClient.put<DeviceTemplate>(
    `/inventory/templates/${id}`,
    data,
  );
  return resp.data;
}

async function deleteTemplate(id: string): Promise<void> {
  await apiClient.delete(`/inventory/templates/${id}`);
}

export function useTemplates(templateType?: string, options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: ["templates", templateType ?? "all"],
    queryFn: () => fetchTemplates(templateType),
    enabled: options?.enabled ?? true,
  });
}

export function usePaginatedTemplates(templateType?: string, skip = 0, limit = 50) {
  return useQuery({
    queryKey: ["templates", "paginated", templateType ?? "all", skip, limit],
    queryFn: () => fetchPaginatedTemplates(templateType, skip, limit),
    placeholderData: keepPreviousData,
  });
}

export function useTemplate(id: string | undefined) {
  return useQuery({
    queryKey: ["templates", id],
    queryFn: () => fetchTemplate(id!),
    enabled: !!id,
  });
}

export function useCreateTemplate() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createTemplate,
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["templates"] }),
  });
}

export function useUpdateTemplate() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateTemplate,
    onError: () => readAgainWithoutWaiting(queryClient, { queryKey: ["templates"] }),
    onSuccess: (updated, { id }) => {
      // Issue #1660: the update answers the template as stored, in the shape
      // the detail read answers (both are TemplateResponse, unredacted for the
      // admin who can update). Write it under useTemplate's key first, so the
      // detail reads it whether the refetch below succeeds, fails, or is still
      // in flight; the template editor compares its form with, and Cancel
      // puts back, that detail. The invalidation still refetches it and the
      // lists; the update settles without waiting for that refetch (issue
      // #1799).
      queryClient.setQueryData<DeviceTemplate>(["templates", id], updated);
      readAgainWithoutWaiting(queryClient, { queryKey: ["templates"] });
    },
  });
}

export function useDeleteTemplate() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteTemplate,
    // Whatever the outcome, the list is read again, and the read is never
    // returned, so the caller hears the outcome without waiting for it
    // (issues #1782, #1799).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["templates"] }),
  });
}
