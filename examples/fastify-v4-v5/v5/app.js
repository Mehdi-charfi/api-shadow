const app = require("fastify")();

app.get("/health", async () => ({ status: "ok" }));

app.get("/products/:category", async (request) => ({
  category: request.params.category,
  query: request.query,
}));

app.listen({ host: "127.0.0.1", port: Number(process.env.PORT || 4001) })
  .catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
