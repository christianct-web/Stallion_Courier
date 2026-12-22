import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** Sent with a request so that repeating it finds the first result. */
export const requestKey = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`;
