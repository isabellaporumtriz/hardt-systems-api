from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from app.main import app  # noqa: F401 - load the full SQLAlchemy model registry
from app.products.repositories import create_product


class ProductRepositoryTest(TestCase):
    def test_create_product_persists_business_unit_and_delivery_type(self):
        db = Mock()

        product = create_product(
            db,
            name="Hardt Meet Fixture",
            slug="hardt-meet-repository-fixture",
            description="Fixture isolada",
            version="test-1",
            price=Decimal("100.00"),
            is_active=True,
            business_unit="hardt_systems",
            delivery_type="licensed",
        )

        self.assertEqual(product.business_unit, "hardt_systems")
        self.assertEqual(product.delivery_type, "licensed")
        db.add.assert_called_once_with(product)
        db.commit.assert_called_once_with()
        db.refresh.assert_called_once_with(product)
