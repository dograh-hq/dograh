import type { AuthUser } from './types';

export function accountProfile(user: AuthUser | null) {
  if (!user) return { name: null, email: null };
  if ('primaryEmail' in user) return { name: user.displayName, email: user.primaryEmail };
  return { name: user.displayName || user.name, email: user.email };
}
