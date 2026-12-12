const paths = [
    "/health",
    "/users/123",
    "/files/images/photo.png",
    "/search?filter[name]=saif&filter[active]=true",
    "/async-error"
];

async function sendRequests(version, baseUrl) {
    console.log(`\n--- ${version} ---`);

    for (const path of paths) {
        try {
            const response = await fetch(baseUrl + path);
            const contentType = response.headers.get("content-type") || "";
            const body = await response.text();

            let data = body;

            if (contentType.includes("application/json")) {
                data = JSON.parse(body);
            }

            if (!response.ok) {
                console.error({
                    path,
                    status: response.status,
                    data: data.slice(0, 150)
                })
            }
            else {
                console.log({
                    path,
                    status: response.status,
                    data
                });
            }
        } catch (error) {
            console.error({
                path,
                error: error.message
            });
        };
    }
}

const baseUrl = process.argv[2] || "http://127.0.0.1:8100";

async function main() {
    await sendRequests("Express 4", baseUrl);
    //   await sendRequests("Express 5", "http://localhost:4001");
}

main().catch(console.error);
