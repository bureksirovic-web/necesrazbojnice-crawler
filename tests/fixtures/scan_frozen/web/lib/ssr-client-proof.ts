// The shared API module also runs in client components.
export async function ssrClientProof(): Promise<string | undefined> {
  return undefined;
}
