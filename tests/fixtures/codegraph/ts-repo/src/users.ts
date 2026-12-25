export interface User {
  id: string;
  username: string;
  passwordHash: string;
}

const USERS: User[] = [];

export function findUser(username: string): User | undefined {
  return USERS.find((u) => u.username === username);
}

export const hashPassword = (password: string): string => {
  return "hash:" + password.length;
};

export function seedUser(username: string): User {
  const user = { id: "u-" + USERS.length, username, passwordHash: hashPassword(username) };
  USERS.push(user);
  return user;
}
