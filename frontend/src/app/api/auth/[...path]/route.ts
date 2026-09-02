import { auth } from "@/lib/auth/server";

/** Proxies all Managed Better Auth API calls through this app's origin. */
export const { GET, POST } = auth.handler();
