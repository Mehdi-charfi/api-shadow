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

app.get("/files/*", (req, res) => {
  res.json({ path: req.params[0] });
});

app.get("/async-error", async (req, res, next) => {
  try {
    throw new Error("Something went wrong");
  } catch (error) {
    next(error);
  }
});

const PORT = 4000;

app.listen(PORT, () => {
  console.log(`Express 4 running on port ${PORT}`);
});
