import { findUser, hashPassword } from "./users";

export class TokenStore {
  private tokens: Map<string, string> = new Map();

  issue(userId: string): string {
    const token = "tok-" + hashPassword(userId);
    this.tokens.set(token, userId);
    return token;
  }

  verify(token: string): boolean {
    return this.tokens.has(token);
  }
}

export function login(username: string, password: string): string | null {
  const user = findUser(username);
  if (!user) return null;
  if (user.passwordHash !== hashPassword(password)) return null;
  const store = new TokenStore();
  return store.issue(user.id);
}
