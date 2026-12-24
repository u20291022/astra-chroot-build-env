extern int proxy_value(void);

int main(void)
{
    return proxy_value() == 42 ? 0 : 1;
}
