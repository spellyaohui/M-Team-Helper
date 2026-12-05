/** 将 axios 错误转成用户可见文案，区分服务不可达。 */
export function describeRequestError(error: any, fallback: string): string {
  if (!error?.response) {
    return '服务不可达，请检查后端是否已启动';
  }
  const detail = error.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) {
    return detail;
  }
  return fallback;
}
