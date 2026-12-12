const express = require("express");

const app = express();

app.use(express.json());

// Health route
app.get("/health", (req, res) => {
  res.json({ status: "ok" });
});

// Path matching example
app.get("/users/:id", (req, res) => {
  res.json({
    id: req.params.id
  });
});

// Query parsing example
app.get("/search", (req, res) => {
  res.json({
    query: req.query
  });
});

app.get("/files/*filepath", (req, res) => {
  res.json({ path: req.params.filepath });
});

app.get("/async-error", async (req, res) => {
  throw new Error("Something went wrong");
});

const PORT = 4001;

app.listen(PORT, () => {
  console.log(`Express 5 running on port ${PORT}`);
});
