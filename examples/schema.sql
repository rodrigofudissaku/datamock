-- A small store: customers place orders of products, and review what they bought.
CREATE TYPE order_status AS ENUM ('pending', 'paid', 'shipped', 'delivered', 'cancelled');

CREATE TABLE customers (
  id          BIGSERIAL PRIMARY KEY,
  email       VARCHAR(255) NOT NULL UNIQUE,
  first_name  VARCHAR(80)  NOT NULL,
  last_name   VARCHAR(80)  NOT NULL,
  tier        TEXT NOT NULL CHECK (tier IN ('free', 'plus', 'pro')),
  country_code CHAR(2) NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ
);

CREATE TABLE products (
  id          UUID PRIMARY KEY,
  sku         VARCHAR(32) NOT NULL UNIQUE,
  name        VARCHAR(120) NOT NULL,
  category    TEXT NOT NULL,
  price       NUMERIC(10, 2) NOT NULL,
  description TEXT
);

CREATE TABLE orders (
  id          UUID PRIMARY KEY,
  customer_id BIGINT NOT NULL REFERENCES customers (id),
  status      order_status NOT NULL,
  total       NUMERIC(12, 2) NOT NULL,
  currency    CHAR(3) NOT NULL,
  placed_at   TIMESTAMPTZ NOT NULL
);

CREATE TABLE order_items (
  order_id    UUID NOT NULL,
  product_id  UUID NOT NULL,
  quantity    INT NOT NULL,
  unit_price  NUMERIC(10, 2) NOT NULL,
  PRIMARY KEY (order_id, product_id),
  FOREIGN KEY (order_id) REFERENCES orders (id),
  FOREIGN KEY (product_id) REFERENCES products (id)
);

CREATE TABLE reviews (
  id          BIGSERIAL PRIMARY KEY,
  product_id  UUID NOT NULL REFERENCES products (id),
  customer_id BIGINT NOT NULL REFERENCES customers (id),
  rating      SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
  body        TEXT,
  created_at  TIMESTAMPTZ NOT NULL
);
