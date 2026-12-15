const baseUrl = process.argv[2] || "http://127.0.0.1:8100";
const paths = [
  "/health",
  "/products/books",
  "/products/books?sort=price",
  "/products/books;sort=price",
];

async function main() {
  for (const path of paths) {
    const response = await fetch(baseUrl + path);
    if (response.status !== 200) {
      throw new Error(`GET ${path} returned HTTP ${response.status}`);
    }
    console.log("GET", path, await response.json());
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
